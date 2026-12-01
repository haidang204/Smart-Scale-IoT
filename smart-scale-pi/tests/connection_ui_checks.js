/* Run with Node, or call runConnectionUIChecks in an isolated V8 harness.
 * Uses actual connection.js with DOM/fetch fixtures; does not measure layout. */
async function runConnectionUIChecks(source, URLClass) {
  const elements = new Map(), calls = [];
  let gate = null;
  class Element {
    constructor() { this.value = ''; this.checked = false; this.disabled = false; this.hidden = false; this.listeners = {}; this.children = []; this.textContent = ''; }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    replaceChildren() { this.children = []; }
    append(child) { this.children.push(child); }
    focus() {}
    showModal() { this.open = true; }
    close() { this.open = false; this.listeners.close?.(); }
  }
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
  };
  const el = name => document.getElementById(`server-${name}`);
  el('mode').value = 'MANUAL'; el('port').value = '8000';
  const fetch = async (path, options = {}) => {
    const body = options.body ? JSON.parse(options.body) : null; calls.push({ path, body });
    if (path.endsWith('/check') && gate) await gate.promise;
    const result = path.endsWith('/login') ? { token: 'synthetic-token', message: 'unlocked' } :
      path === '/api/operator/connection' ? { active_url: 'http://192.168.137.1:8000', last_known_good_url: 'http://192.168.137.1:8000', mode: 'MANUAL', config_valid: true } :
      path.endsWith('/discover') ? { candidates: [{ url: 'http://192.168.50.4:8000', check_id: 'auto-4', message: 'unverified' }], message: 'unverified' } :
      path.endsWith('/check') ? { check_id: `check-${body.ip}`, message: 'unverified' } : { message: 'saved' };
    return { ok: true, status: 200, json: async () => result };
  };
  new Function('document', 'fetch', 'URL', source)(document, fetch, URLClass);
  const input = (name, value) => { el(name).value = value; el(name).listeners.input?.(); };
  const click = async name => { if (el(name).disabled) throw Error(`${name} disabled`); return el(name).listeners.click(); };
  const attest = () => { el('same-backend').checked = true; el('same-backend').listeners.change(); };
  await click('settings-open'); el('password').value = 'synthetic-password';
  await el('unlock').listeners.submit({ preventDefault() {} });
  input('ip', '192.168.50.1'); await click('check'); attest();
  if (el('save').disabled) throw Error('valid check should enable save');
  input('ip', '192.168.50.2'); if (!el('save').disabled) throw Error('old result survived IP edit');
  let resolve; gate = { promise: new Promise(r => { resolve = r; }) };
  const late = click('check'); await Promise.resolve();
  input('ip', '192.168.50.3'); resolve(); await late; gate = null; attest();
  if (!el('save').disabled) throw Error('late response accepted after IP edit');
  await click('check'); attest(); await click('save');
  const saves = calls.filter(x => x.path.endsWith('/save'));
  if (saves.length !== 1 || saves[0].body.ip !== '192.168.50.3' || saves[0].body.check_id !== 'check-192.168.50.3') throw Error('wrong saved binding');
  input('mode', 'AUTO'); await click('check');
  el('candidates').children[0].children[0].listeners.click(); attest();
  if (el('save').disabled) throw Error('AUTO selection failed');
  input('port', '8001'); if (!el('save').disabled) throw Error('old result survived port edit');
  await click('close');
  if (!calls.some(x => x.path.endsWith('/logout'))) throw Error('close did not log out');
  return { status: 'PASS', checks: ['offline initialization', 'operator unlock', 'IP edit invalidation', 'late response rejection', 'exact save binding', 'AUTO selection', 'port edit invalidation', 'close/logout'] };
}
if (typeof module !== 'undefined') module.exports = runConnectionUIChecks;
if (typeof require === 'function' && require.main === module) {
  const fs = require('node:fs');
  const path = require('node:path');
  runConnectionUIChecks(fs.readFileSync(path.join(__dirname, '../ui/connection.js'), 'utf8'), URL)
    .then(result => console.log(JSON.stringify({ ...result, layers: runConnectionLayerChecks(fs.readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8')) }))).catch(error => { console.error(error); process.exitCode = 1; });
}

function runConnectionLayerChecks(source) {
  const start = source.indexOf('function syncLayers() {');
  const end = source.indexOf('new MutationObserver(syncLayers)', start);
  if (start < 0 || end < 0) throw Error('missing layer integration');
  let focused = false;
  const button = { focus() { focused = true; } };
  const layer = hidden => ({ hidden, contains: () => false, querySelector: () => button });
  const main = {}, panel = {}, server = layer(false); server.open = false;
  const document = { activeElement: null, querySelector: () => main,
    getElementById: id => id === 'server-settings' ? server : layer(true) };
  const sync = new Function('document','paymentScreen','dialog','singleTypeDialog','notificationPanel',
    'focusedLayer','layerFocus','focusBeforeLayer', source.slice(start, end) + ';return syncLayers;')(
      document, layer(true), layer(true), layer(true), panel, null, new WeakMap(), null);
  sync(); if (main.inert) throw Error('closed settings blocked shopping');
  server.open = true; sync();
  if (!main.inert || !focused) throw Error('settings modal did not receive focus');
  server.open = false; sync(); if (main.inert) throw Error('closing settings did not restore shopping');
  return { status: 'PASS', checks: ['native settings modal joins focus layers', 'closing settings restores shopping focus boundary'] };
}
if (typeof module !== 'undefined') module.exports.layers = runConnectionLayerChecks;
