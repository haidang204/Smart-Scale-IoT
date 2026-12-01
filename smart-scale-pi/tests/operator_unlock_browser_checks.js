/* Real DOM/native form checks. Mount actual settings HTML/CSS/JS; mock fetch only.
 * No production password, token, Backend or SQLite access. */
async function runOperatorUnlockBrowserChecks(html, source, css) {
  const checks = [];
  const expect = (name, condition) => { if (!condition) throw new Error(name); checks.push(name); };
  const settle = async () => {
    for (let i = 0; i < 12; i++) await Promise.resolve();
    // Native dialog close is a queued DOM task, not a synchronous mock callback.
    await new Promise(resolve => setTimeout(resolve, 0));
  };
  const mount = async (scenario = '') => {
    document.body.innerHTML = html;
    const style = document.createElement('style'); style.textContent = css; document.head.append(style);
    const state = { calls: [], session: '', expired: false, release: null, scenario };
    const reply = (status, body) => ({ ok: status < 400, status, json: async () => body });
    const fetch = async (path, options = {}) => {
      state.calls.push(path);
      if (path.endsWith('/login')) {
        if (scenario === 'network') throw new TypeError('isolated network error');
        if (scenario === 'html') return { ok: false, status: 404, json: async () => { throw new SyntaxError('fixture HTML'); } };
        if (scenario === 'bad-schema') return reply(200, { message: 'fixture' });
        if (scenario === 'wrong-password') return reply(403, { token: null, message: 'Mật khẩu không đúng hoặc thử quá nhiều. Kiểm tra tại Pi.' });
        if (scenario === 'local-peer') return reply(403, { code: 'LOCAL_ONLY', message: 'Kết nối không được nhận là loopback trên Pi. Không thể mở khóa. Operator kiểm tra địa chỉ Kiosk và NAT/proxy; không cần đổi mật khẩu.' });
        state.session = 'isolated-browser-session-' + state.calls.length;
        const session = state.session;
        if (scenario === 'slow' || scenario === 'close-pending') await new Promise(resolve => { state.release = resolve; });
        return reply(200, { token: session, message: 'Đã mở khóa 10 phút.' });
      }
      if (path.endsWith('/logout')) {
        if (options.headers.Authorization === 'Bearer ' + state.session) state.session = '';
        return reply(200, { message: 'Đã khóa cài đặt.' });
      }
      if (state.expired || !state.session || options.headers.Authorization !== 'Bearer ' + state.session)
        return reply(401, { code: 'OPERATOR_REQUIRED', message: 'Cần mở khóa operator; phiên có thể đã hết hạn.' });
      if (scenario === 'status-error') return reply(503, { message: 'Connection Manager chưa được gắn vào phiên Main này.' });
      if (path.endsWith('/discover')) return reply(200, { candidates: [], message: 'Backend chưa chạy.', network: 'NO_DEFAULT_GATEWAY' });
      if (path.endsWith('/check')) return reply(200, { code: 'BACKEND_NOT_RUNNING', message: 'Backend chưa chạy.' });
      return reply(200, { active_url: 'http://192.168.137.1:8000', last_known_good_url: 'http://192.168.137.1:8000', mode: 'AUTO', config_valid: true });
    };
    new Function('document', 'fetch', 'URL', source)(document, fetch, URL);
    const el = name => document.getElementById('server-' + name);
    el('settings-open').click(); el('password').value = 'synthetic-fixture-password';
    return { state, el, submit: async () => { el('unlock').requestSubmit(); await settle(); } };
  };
  let fixture = await mount(); await fixture.submit();
  expect('correct password transitions to configuration', fixture.el('unlock').hidden && !fixture.el('controls').hidden);
  expect('AUTO MANUAL IP port current URL visible', fixture.el('mode').options.length === 2 && fixture.el('ip').value === '192.168.137.1' && fixture.el('port').value === '8000' && fixture.el('current').textContent.includes('192.168.137.1'));
  fixture.el('check').click(); await settle();
  expect('same session authorizes next request while Backend offline', !fixture.el('controls').hidden && fixture.el('message').textContent.includes('Backend chưa chạy'));
  expect('no Backend request or cookie needed', fixture.state.calls.every(path => path.startsWith('/api/operator/')));
  fixture.state.expired = true; fixture.el('check').click(); await settle();
  expect('session expiration relocks with Vietnamese error', !fixture.el('unlock').hidden && fixture.el('controls').hidden && fixture.el('message').textContent.includes('hết hạn'));
  fixture = await mount('wrong-password'); await fixture.submit();
  expect('incorrect password remains locked with visible error', !fixture.el('unlock').hidden && fixture.el('controls').hidden && fixture.el('message').textContent.includes('không đúng'));
  expect('password cleared and button available after rejection', fixture.el('password').value === '' && !fixture.el('unlock-button').disabled);
  fixture = await mount('local-peer'); await fixture.submit();
  expect('local peer 403 stays locked and visibly explains NAT/proxy', !fixture.el('unlock').hidden && fixture.el('controls').hidden && fixture.el('message').textContent.includes('NAT/proxy') && fixture.state.calls.filter(x => x.endsWith('/login')).length === 1);
  fixture = await mount('slow'); fixture.el('unlock').requestSubmit(); fixture.el('unlock').requestSubmit();
  expect('concurrent submits issue one login request', fixture.state.calls.filter(x => x.endsWith('/login')).length === 1);
  fixture.state.release(); await settle();
  expect('duplicate click no longer invalidates session', !fixture.el('controls').hidden);
  await new Promise(resolve => { fixture.el('settings').addEventListener('close', resolve, { once: true }); fixture.el('close').click(); }); await settle();
  expect('close logs out and hides protected controls', !fixture.state.session && fixture.el('controls').hidden);
  fixture.el('settings-open').click();
  expect('reopen requires password again', !fixture.el('unlock').hidden && fixture.el('controls').hidden);
  for (const [scenario, text] of [['html', 'phản hồi không hợp lệ'], ['bad-schema', 'phiên hợp lệ'], ['network', 'giao diện cục bộ'], ['status-error', 'phiên Main']]) {
    fixture = await mount(scenario); await fixture.submit();
    expect(scenario + ' failure is visible and stays locked', !fixture.el('unlock').hidden && fixture.el('controls').hidden && fixture.el('message').textContent.includes(text));
  }
  fixture = await mount('close-pending'); fixture.el('unlock').requestSubmit(); fixture.el('close').click();
  fixture.state.release(); await settle();
  expect('close during login revokes late session', !fixture.state.session && fixture.el('controls').hidden);
  fixture = await mount(); await fixture.submit();
  return { status: 'PASS', checks, count: checks.length, rendering: 'real DOM/native dialog/form, actual HTML/CSS/connection.js, fetch fixtures only' };
}
