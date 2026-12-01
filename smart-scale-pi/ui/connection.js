/* Local operator settings only. No Backend credentials or browser storage. */
(() => {
  // Opt-in diagnostics: no payload/header/token/error text is ever recorded.
  const diagnosticsEnabled = typeof window !== 'undefined' &&
    (window.smartScaleOperatorDiagnosticEnabled === true || new URLSearchParams(window.location.search).get('operator_diagnostics') === '1');
  const diagnosticRows = [];
  let diagnosticCounter = 0;
  let lastDiagnosticPoll = 0;
  const trace = diagnosticsEnabled ? {
    request(method, path) {
      const request_id = Date.now().toString(16).slice(-8).padStart(8, '0') + (++diagnosticCounter).toString(16).padStart(8, '0');
      const sampled = path !== '/api/state' || Date.now() - lastDiagnosticPoll >= 10000;
      if (sampled && path === '/api/state') lastDiagnosticPoll = Date.now();
      const context = { method, path, request_id, sampled, headers: { 'X-Operator-Request-ID': request_id } };
      if (sampled) this.emit({ method, path, request_id, reason: 'REQUEST' });
      return context;
    },
    response(context, status) {
      if (context?.sampled) this.emit({ method: context.method, path: context.path, request_id: context.request_id, status, reason: 'RESPONSE' });
    },
    transition(ui_state, reason) { this.emit({ ui_state, reason }); },
    emit(row) {
      if (diagnosticRows.length >= 200) return;
      diagnosticRows.push(row);
      console.info('OPERATOR_UI_DIAG ' + JSON.stringify(row));
    },
    events: diagnosticRows,
  } : null;
  if (trace) window.smartScaleOperatorTrace = trace;
  const el = (id) => document.getElementById(`server-${id}`);
  const dialog = el('settings');
  if (trace) {
    let observedState = '';
    new MutationObserver(() => {
      const next = !dialog.open ? 'CLOSED' : el('controls').hidden ? 'LOCKED' : 'UNLOCKED';
      if (next !== observedState) { observedState = next; trace.transition(next, 'DOM_OBSERVED'); }
    }).observe(dialog, { subtree: true, attributes: true, attributeFilter: ['open', 'hidden'] });
    window.addEventListener('error', () => trace.transition('ERROR', 'JAVASCRIPT_ERROR'));
    window.addEventListener('unhandledrejection', () => trace.transition('ERROR', 'UNHANDLED_REJECTION'));
  }
  let token = '', checkId = '', checkedSignature = '', generation = 0, busy = false, status = {};
  let unlockPending = false;
  const signature = () => JSON.stringify([el('mode').value, el('ip').value, el('port').value]);
  const message = (text) => { el('message').textContent = text || ''; };
  function syncButtons() {
    el('save').disabled = busy || !checkId || signature() !== checkedSignature || !el('same-backend').checked;
    el('check').disabled = busy;
  }
  function invalidate() {
    generation++; checkId = ''; checkedSignature = ''; el('same-backend').checked = false; syncButtons();
  }
  async function api(path, body) {
    const headers = { Accept: 'application/json' };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const requestTrace = trace?.request(body === undefined ? 'GET' : 'POST', `/api/operator/${path}`);
    Object.assign(headers, requestTrace?.headers || {});
    let response;
    try {
      response = await fetch(`/api/operator/${path}`, {
        method: body === undefined ? 'GET' : 'POST', headers,
        body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store',
      });
    } catch {
      trace?.response(requestTrace, 0);
      throw new Error('Không kết nối được giao diện cục bộ trên Pi. Kiểm tra Main và thử lại.');
    }
    trace?.response(requestTrace, response.status);
    let result;
    try { result = await response.json(); }
    catch { throw new Error(`API cục bộ trả phản hồi không hợp lệ (HTTP ${response.status}). Tải lại trang; nếu vẫn lỗi, kiểm tra phiên Main.`); }
    if (!result || typeof result !== 'object' || Array.isArray(result)) {
      throw new Error('API cục bộ trả sai định dạng. Tải lại trang và kiểm tra phiên Main.');
    }
    if (!response.ok) {
      if (response.status === 401) {
        token = ''; el('unlock').hidden = false; el('controls').hidden = true; invalidate();
        message(result.message || 'Phiên operator đã hết hạn. Vui lòng mở khóa lại.');
      }
      throw new Error(result.message || 'Không thực hiện được cài đặt.');
    }
    return result;
  }
  async function refresh() {
    const result = await api('connection');
    if (typeof result.active_url !== 'string' || !['AUTO', 'MANUAL'].includes(result.mode)) {
      throw new Error('API cấu hình không tương thích với giao diện. Kiểm tra phiên Main và tải lại trang.');
    }
    status = result;
    el('current').textContent = status.active_url || 'Chưa cấu hình';
    el('lkg').textContent = status.last_known_good_url || 'Chưa có';
    el('pending').textContent = status.pending_url ? `Chờ khởi động lại có kiểm soát: ${status.pending_url}` : '';
    el('cancel-pending').hidden = !status.restart_required;
    el('repair').hidden = status.config_valid;
    if (status.notice) message(status.notice);
  }
  function fill(url) {
    try { const parsed = new URL(url); el('ip').value = parsed.hostname; el('port').value = parsed.port || '8000'; }
    catch { el('ip').value = ''; el('port').value = '8000'; }
  }
  el('settings-open').addEventListener('click', () => {
    invalidate(); el('unlock').hidden = false; el('controls').hidden = true;
    message('Cài đặt tải từ Pi, dùng được khi Backend offline. Cần mật khẩu operator.');
    dialog.showModal(); el('password').focus(); trace?.transition('LOCKED', 'MODAL_OPEN');
  });
  el('unlock').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (unlockPending) { trace?.transition('LOGIN_PENDING', 'DUPLICATE_SUBMIT_IGNORED'); return; }
    unlockPending = true; trace?.transition('LOGIN_PENDING', 'SUBMIT');
    el('unlock-button').disabled = true;
    el('password').disabled = true;
    message('Đang mở khóa operator…');
    const requestGeneration = generation;
    try {
      const result = await api('login', { password: el('password').value });
      if (generation !== requestGeneration || !dialog.open) {
        trace?.transition('LOCKED', dialog.open ? 'STALE_GENERATION' : 'DIALOG_CLOSED');
        if (result.token) fetch('/api/operator/logout', { method: 'POST', headers: { Authorization: `Bearer ${result.token}`, 'Content-Type': 'application/json' }, body: '{}' }).catch(() => {});
        return;
      }
      if (typeof result.token !== 'string' || !result.token) {
        throw new Error('API mở khóa không trả phiên hợp lệ. Kiểm tra phiên Main và tải lại trang.');
      }
      el('password').value = ''; token = result.token;
      // Keep the form locked until the same session can read connection status.
      trace?.transition('LOGIN_PENDING', 'STATUS_CHECK');
      await refresh();
      if (generation !== requestGeneration || !dialog.open) { trace?.transition('LOCKED', dialog.open ? 'STALE_GENERATION' : 'DIALOG_CLOSED'); return; }
      invalidate();
      el('mode').value = status.mode; fill(status.active_url);
      el('unlock').hidden = true; el('controls').hidden = false; trace?.transition('UNLOCKED', 'STATUS_ACCEPTED');
      message(status.notice || result.message || 'Đã mở khóa cài đặt.'); el('mode').focus();
    } catch (error) {
      trace?.transition('LOCKED', 'LOGIN_FAILED');
      lock(); message(error.message || 'Không mở khóa được operator. Vui lòng thử lại.');
      el('message').scrollIntoView?.({ block: 'nearest' });
    } finally {
      unlockPending = false;
      el('unlock-button').disabled = false;
      el('password').disabled = false;
    }
  });
  ['ip', 'port', 'mode'].forEach((name) => el(name).addEventListener('input', () => {
    invalidate(); el('candidates').replaceChildren(); message('Địa chỉ/chế độ đã đổi. Cần kiểm tra lại.');
  }));
  el('same-backend').addEventListener('change', syncButtons);
  el('check').addEventListener('click', async () => {
    invalidate(); const requestGeneration = generation; const requestSignature = signature();
    busy = true; syncButtons(); el('candidates').replaceChildren(); message('Đang kiểm tra kết nối, chưa gửi Device key…');
    try {
      if (el('mode').value === 'AUTO') {
        const result = await api('connection/discover', {});
        if (generation !== requestGeneration || signature() !== requestSignature) return;
        message(`${result.message}\n${result.network === 'NO_DEFAULT_GATEWAY' ? 'Không có default gateway; có thể nhập IP thủ công.' : ''}`);
        for (const candidate of result.candidates) {
          const row = document.createElement('p'); row.textContent = `${candidate.url}: ${candidate.message}`;
          if (candidate.check_id) {
            const choose = document.createElement('button'); choose.type = 'button'; choose.textContent = 'Chọn địa chỉ này';
            choose.addEventListener('click', () => {
              invalidate(); fill(candidate.url); checkId = candidate.check_id; checkedSignature = signature();
              message('Đã chọn địa chỉ, chưa xác minh danh tính. Đối chiếu cùng Backend trên laptop trước khi xác nhận.'); syncButtons();
            }); row.append(choose);
          }
          el('candidates').append(row);
        }
      } else {
        const result = await api('connection/check', { ip: el('ip').value, port: el('port').value });
        if (generation !== requestGeneration || signature() !== requestSignature) return;
        checkId = result.check_id || ''; checkedSignature = checkId ? requestSignature : ''; message(result.message);
      }
    } catch (error) { if (generation === requestGeneration) message(error.message); }
    finally { busy = false; syncButtons(); }
  });
  el('save').addEventListener('click', async () => {
    if (busy || !checkId || signature() !== checkedSignature) return;
    busy = true; syncButtons();
    try {
      const result = await api('connection/save', { check_id: checkId, mode: el('mode').value,
        ip: el('ip').value, port: el('port').value, same_backend_confirmed: el('same-backend').checked });
      invalidate(); await refresh(); message(result.message);
    } catch (error) { invalidate(); message(error.message); }
    finally { busy = false; syncButtons(); }
  });
  el('use-lkg').addEventListener('click', () => { invalidate(); el('mode').value = 'MANUAL'; fill(status.last_known_good_url); message('Đã nhập cấu hình cũ. Kiểm tra lại rồi xác nhận cùng Backend trước khi lưu.'); });
  for (const [id, path] of [['cancel-pending', 'cancel'], ['repair', 'repair']]) {
    el(id).addEventListener('click', async () => {
      try { await api(`connection/${path}`, {}); invalidate(); await refresh(); message('Đã xử lý yêu cầu; địa chỉ đang chạy giữ nguyên.'); }
      catch (error) { message(error.message); }
    });
  }
  function lock() {
    const oldToken = token; token = ''; invalidate(); el('password').value = ''; el('candidates').replaceChildren();
    el('unlock').hidden = false; el('controls').hidden = true;
    if (oldToken) fetch('/api/operator/logout', { method: 'POST', headers: { Authorization: `Bearer ${oldToken}`, 'Content-Type': 'application/json' }, body: '{}' }).catch(() => {});
  }
  el('close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => { trace?.transition('LOCKED', 'DIALOG_CLOSE'); lock(); });
})();
