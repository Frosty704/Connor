// MCP servers module UI. One collapsible entry per server (LED, name, kind, status, On) with its
// fields - transport; URL + token for HTTP servers; program, arguments, environment and working
// folder for stdio servers - its integration's settings (modules/integrations/<id>.js), tools,
// recent error output, Test and Remove. Below: "Add a server" (custom or an integration preset)
// and "Install a package" (private npm or Python/uv installs into Connor\tools\mcp\).
// Servers live in settings.modules.mcp_servers.servers; tokens and environment secrets live in the
// keyring (mcp_servers.set_token, the Keys tab), never in settings.
import { defineModule } from './registry.js';
import { integrationDef } from './integrations.js';
import { h, clear } from '../dom.js';
import { isUnavailable } from '../ws.js';

const TRANSPORTS = [['http', 'Streamable HTTP'], ['sse', 'Legacy SSE'], ['auto', 'HTTP, detect'], ['stdio', 'Program (stdio)']];
const KIND = { http: 'http', sse: 'sse', auto: 'http', stdio: 'program' };
const CONFIRM = [['all', 'Ask for every call'], ['non_readonly', 'Ask unless read-only'], ['never', 'Don’t ask']];
const NAME_RE = /^[a-z0-9][a-z0-9_]{0,23}$/;
const ENV_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const SECRET_RE = /^secret:[A-Za-z0-9_]{1,64}$/;
const LS_OPEN = 'connor.mcp_servers.open';

const sel = (opts, value) => {
  const el = h('select', opts.map(([v, l]) => h('option', { value: v }, l)));
  el.value = value;
  return el;
};
const lampCls = led => 'lamp' + (led === 'on' ? ' on' : led === 'warn' ? ' warn' : led === 'err' ? ' err' : '');
const loadOpen = () => { try { return new Set(JSON.parse(localStorage.getItem(LS_OPEN) || '[]')); } catch { return new Set(); } };
const saveOpen = s => { try { localStorage.setItem(LS_OPEN, JSON.stringify([...s])); } catch { /* ignore */ } };
const lines = text => String(text || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
const fmtEnv = env => Object.entries(env || {}).map(([k, v]) => `${k}=${v}`).join('\n');

/** "KEY=value" lines -> {KEY: value}; throws with a message the user can act on. */
function parseEnv(text) {
  const out = {};
  for (const line of lines(text)) {
    const i = line.indexOf('=');
    const k = i > 0 ? line.slice(0, i).trim() : '';
    const v = i > 0 ? line.slice(i + 1).trim() : '';
    if (!ENV_RE.test(k)) throw new Error(`"${line}" - write one KEY=value per line`);
    if (v.startsWith('secret:') && !SECRET_RE.test(v)) throw new Error(`${k}: secret names are letters, digits and _`);
    out[k] = v;
  }
  return out;
}

/** Client-side check before saving (the core validates again). -> message or ''. */
function problem(s) {
  if (!NAME_RE.test(s.name || '')) return 'Name: 1-24 characters a-z, 0-9 and _.';
  if (s.transport === 'stdio') {
    if (!String(s.command || '').trim()) return 'Enter the program to start (for example node, or the full path of an .exe).';
    if (/\.ps1$/i.test(s.command)) return 'PowerShell scripts can’t be started; use node, python or an .exe.';
  } else if (!/^https?:\/\/\S+/i.test(s.url || '')) return 'The URL must start with http:// or https://.';
  return '';
}

function section(body, m) {
  const { conn, store } = m;
  const PATH = 'modules.mcp_servers.servers';
  const servers = () => JSON.parse(JSON.stringify(store.get(PATH) || []));
  const save = list => store.patch(PATH, list);
  let infos = {};                       // name -> mcp_servers.status entry
  let catalog = [];                     // mcp_servers.integrations
  const open = loadOpen();
  const moreOpen = new Set();          // entries whose More group is open (they rebuild on every save)
  const entries = new Map();            // name -> entry record
  const list = h('div.mcplist');
  const empty = h('div.dim', 'No servers yet - add one below.');
  const warn = h('div.note.warn.hidden');

  async function update(name, fn) {
    const l = servers();
    const s = l.find(x => x.name === name);
    if (!s) return false;
    fn(s);
    const p = problem(s);
    if (p) { m.toast(`${name}: ${p}`, 'warn'); return false; }
    try { await save(l); return true; } catch (e) { m.toast(`${name}: ${e.message}`, 'err'); return false; }
  }
  const keyOf = s => JSON.stringify({ ...s, integration_settings: undefined });

  // ------------------------------------------------------------ one server entry
  function entry(s) {
    const name = s.name;
    const integ = s.integration ? integrationDef(s.integration) : null;
    const integName = s.integration ? ((catalog.find(c => c.id === s.integration) || {}).name || s.integration) : '';
    const tw = h('span.modtw', '▸');
    const lamp = h('span.lamp');
    const stat = h('span.mcpstat');
    const on = h('input', { type: 'checkbox', checked: s.enabled !== false, title: 'Turn this server on or off' });
    on.addEventListener('change', () => update(name, x => { x.enabled = on.checked; }).then(ok => { if (!ok) on.checked = !on.checked; }));
    const head = h('div.mcphead', { role: 'button', tabindex: 0, title: 'Show / hide this server' },
      tw, lamp, h('span.mcpname', name),
      h('span.mcptag', [integName, KIND[s.transport || 'http']].filter(Boolean).join(' · ')),
      h('span.grow'), stat, h('label.check.modenable', { onclick: e => e.stopPropagation() }, on, 'On'));

    // fields (edited copy; saved when valid)
    const cur = JSON.parse(JSON.stringify(s));
    const commit = () => update(name, x => Object.assign(x, cur));
    const tr = sel(TRANSPORTS, cur.transport || 'http');
    const url = h('input', { type: 'text', value: cur.url || '', spellcheck: false, style: { width: '100%' },
      title: 'http:// or https:// address of the MCP server' });
    const cmd = h('input', { type: 'text', value: cur.command || '', spellcheck: false, style: { width: '100%' },
      title: 'The program Connor starts: node, python, an .exe (npm/npx shims are run through node; .ps1 is not allowed)' });
    const args = h('textarea', { rows: 2, spellcheck: false, title: 'One argument per line' }, (cur.args || []).join('\n'));
    const env = h('textarea', { rows: 2, spellcheck: false,
      title: 'One KEY=value per line. secret:<name> reads the value from the Windows Credential Manager (Keys tab) when the server starts' },
    fmtEnv(cur.env));
    const cwd = h('input', { type: 'text', value: cur.cwd || '', spellcheck: false, style: { width: '100%' },
      title: 'Folder the program runs in (empty: Connor\\data\\mcp\\<name>)' });
    const cf = sel(CONFIRM, cur.confirm || 'never');
    const tokenIn = h('input', { type: 'password', style: { width: '140px' }, autocomplete: 'off',
      title: `Token for ${name} (stored in the Windows Credential Manager, sent as the ${s.auth_header || 'Authorization'} header)` });
    const tokenBtn = h('button.small', { onclick: () => setToken(name, tokenIn) }, 'Set token');
    const fieldNote = h('div.note.warn.hidden');
    const httpRows = [h('label', 'URL:'), url, h('label', 'Token:'), h('div.row', tokenIn, tokenBtn,
      h('span.dim', 'optional; kept in the Credential Manager'))];
    const stdioRows = [h('label', 'Program:'), cmd, h('label', 'Arguments:'), args,
      h('label', 'Environment:'), env];
    const cwdRows = [h('label', 'Working folder:'), cwd];
    const maxT = h('input', { type: 'number', min: 1, max: 200, value: cur.max_tools || 100, style: { width: '70px' },
      title: 'How many of this server’s tools Connor offers (they load on demand, so a high limit costs little)' });
    maxT.addEventListener('change', () => {
      const n = Math.round(+maxT.value);
      if (n >= 1 && n <= 200) { cur.max_tools = n; tryCommit(); } else maxT.value = cur.max_tools || 100;
    });
    const notes = h('textarea', { rows: 3, spellcheck: true, maxLength: 2000,
      title: 'Told to Connor while this server is connected: how its tools really work, which arguments a task needs, defaults to use' },
    cur.notes || '');
    notes.addEventListener('change', () => { cur.notes = notes.value.trim(); tryCommit(); });
    const summaryIn = h('input', { type: 'text', value: cur.summary || '', maxLength: 300, spellcheck: true, style: { width: '100%' },
      title: 'One line saying what this server covers, for Connor’s list of connected servers. Empty: written automatically.' });
    summaryIn.addEventListener('change', () => { cur.summary = summaryIn.value.trim(); tryCommit(); });
    const autoSummary = h('span.dim', 'Empty: Connor writes one from the server’s tools.');
    const form = h('div.form', h('label', 'Transport:'), tr, ...httpRows, ...stdioRows, h('label', 'Confirm:'), h('div.row.wrap', cf,
        h('span.dim', 'the only setting for whether a call asks (for foobar2000 it also decides its playlist questions); how long a question waits is Ask waits in the General tab')),
      h('label', 'Notes for Connor:'), h('div.col', notes,
        h('span.dim', 'Optional. Explains this server’s tools to Connor when their own descriptions are thin.')));
    const more = h('details.fold.plain', { open: moreOpen.has(name) || null }, h('summary', 'More'),
      h('div.form', ...cwdRows,
        h('label', 'Max tools:'), h('div.row', maxT, h('span.dim', 'tools offered from this server (1–200)')),
        h('label', 'Covers:'), h('div.col', summaryIn, autoSummary)));
    more.addEventListener('toggle', () => { if (more.open) moreOpen.add(name); else moreOpen.delete(name); });
    const showTransport = () => {
      const isStdio = tr.value === 'stdio';
      httpRows.forEach(el => el.classList.toggle('hidden', isStdio));
      [...stdioRows, ...cwdRows].forEach(el => el.classList.toggle('hidden', !isStdio));
    };
    const tryCommit = () => {
      const p = problem(cur);
      fieldNote.classList.toggle('hidden', !p);
      fieldNote.textContent = p;
      if (!p) commit();
    };
    tr.addEventListener('change', () => { cur.transport = tr.value; showTransport(); tryCommit(); });
    url.addEventListener('change', () => { cur.url = url.value.trim(); tryCommit(); });
    cmd.addEventListener('change', () => { cur.command = cmd.value.trim(); tryCommit(); });
    args.addEventListener('change', () => { cur.args = lines(args.value); tryCommit(); });
    cwd.addEventListener('change', () => { cur.cwd = cwd.value.trim(); tryCommit(); });
    cf.addEventListener('change', () => { cur.confirm = cf.value; tryCommit(); });
    env.addEventListener('change', () => {
      try { cur.env = parseEnv(env.value); } catch (e) { fieldNote.textContent = `Environment: ${e.message}`; fieldNote.classList.remove('hidden'); return; }
      tryCommit();
    });
    showTransport();

    // integration settings
    const infoFns = new Set();
    let integBox = null;
    if (s.integration) {
      integBox = h('fieldset.mcpinteg', h('legend', integName || s.integration));
      if (integ && integ.section) {
        const ix = {
          conn, store, toast: m.toast,
          get server() { return servers().find(x => x.name === name) || s; },
          value: k => ((ix.server.integration_settings) || {})[k],
          save: patch => update(name, x => { x.integration_settings = { ...(x.integration_settings || {}), ...patch }; }),
          request: (c, d, o) => m.request(c, d, o),
          isRunning: () => m.isRunning(),
          onInfo: fn => infoFns.add(fn),
        };
        try { integ.section(integBox, ix); } catch (e) { integBox.append(h('div.note.err', `This integration’s settings failed to load: ${e.message}`)); }
      } else integBox.append(h('div.dim', 'No settings.'));
    }
    const tools = h('div.dim');
    const errNote = h('div.note.err.hidden');
    const capText = h('span');
    const capBtn = h('button.small', { onclick: () => {
      const want = Number(capBtn.dataset.want) || 200;
      cur.max_tools = want; maxT.value = want; tryCommit();
    } }, 'Offer all');
    const capNote = h('div.note.warn.hidden', capText, ' ', capBtn);
    const log = h('pre.mcplog');
    const test = h('button.small', { onclick: () => testServer(name, test) }, 'Test');
    const rm = h('button.small.danger', { onclick: () => {          // two clicks (no native dialogs)
      if (rm.dataset.armed) { const l = servers().filter(x => x.name !== name); save(l).catch(e => m.toast(e.message, 'err')); return; }
      rm.dataset.armed = '1';
      rm.textContent = 'Click to remove';
      setTimeout(() => { if (rm.isConnected) { delete rm.dataset.armed; rm.textContent = 'Remove'; } }, 3000);
    } }, 'Remove');
    const bodyEl = h('div.mcpbody', form, more, fieldNote, integBox, tools, capNote, errNote, log, h('div.row', test, rm));
    const el = h('div.mcpsrv', { dataset: { server: name } }, head, bodyEl);
    const applyOpen = () => {
      const isOpen = open.has(name);
      tw.textContent = isOpen ? '▾' : '▸';
      bodyEl.classList.toggle('hidden', !isOpen);
      el.classList.toggle('open', isOpen);
    };
    const toggle = () => { if (open.has(name)) open.delete(name); else open.add(name); saveOpen(open); applyOpen(); };
    head.addEventListener('click', toggle);
    head.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
    applyOpen();

    function status(inf) {
      inf = inf || {};
      const enabled = s.enabled !== false;
      const led = !enabled || !m.isRunning() ? 'off' : (inf.led || 'off');
      lamp.className = lampCls(led);
      lamp.title = inf.detail || inf.text || '';
      stat.textContent = !enabled ? 'Off' : !m.isRunning() ? 'Module off' : (inf.text || 'Not connected');
      stat.title = inf.detail || inf.error || '';
      el.classList.toggle('off', !enabled);
      el.classList.toggle('bad', enabled && led === 'err');
      test.disabled = !m.isRunning() || !enabled;
      tokenBtn.disabled = !m.isRunning();
      tokenBtn.textContent = inf.token_set ? 'Replace token' : 'Set token';
      const t = inf.tools || [];
      tools.textContent = t.length ? `${t.length} tools: ${t.slice(0, 8).join(', ')}${t.length > 8 ? ', …' : ''}`
        + (inf.server && inf.server.name ? ` · ${inf.server.name} ${inf.server.version || ''}` : '') : '';
      tools.title = t.join('\n');
      autoSummary.textContent = !cur.summary && inf.summary ? `Now: “${inf.summary}” (written automatically; type your own to replace it)`
        : 'Empty: Connor writes one from the server’s tools.';
      const dropped = enabled && m.isRunning() && inf.state === 'connected' ? (inf.dropped || []) : [];
      const total = t.length + dropped.length;
      capNote.classList.toggle('hidden', !dropped.length);
      capText.textContent = dropped.length ? `${dropped.length} of ${total} tools are over the limit and left out `
        + `(${dropped.slice(0, 4).join(', ')}${dropped.length > 4 ? ', …' : ''}).` : '';
      capBtn.dataset.want = String(Math.min(200, total));
      capBtn.textContent = total > 200 ? 'Offer 200 (the maximum)' : `Offer all ${total}`;
      const problemText = enabled && m.isRunning() && (inf.led === 'err' || inf.state === 'restarting') ? (inf.detail || inf.error || '') : '';
      errNote.classList.toggle('hidden', !problemText);
      errNote.textContent = problemText;
      log.textContent = problemText && inf.log && inf.log.length ? inf.log.join('\n') : '';
      infoFns.forEach(fn => { try { fn(inf); } catch (e) { console.error(e); } });
    }
    return { el, key: keyOf(s), status, stale: false };
  }

  function render() {
    const l = servers();
    const names = new Set(l.map(s => s.name));
    for (const [name, e] of entries) {
      if (!names.has(name)) { e.el.remove(); entries.delete(name); }
    }
    for (const s of l) {
      let e = entries.get(s.name);
      if (!e || e.key !== keyOf(s)) {
        if (e && e.el.contains(document.activeElement)) e.stale = true;      // don't pull a field from under the user
        else {
          const fresh = entry(s);
          if (e) e.el.replaceWith(fresh.el);
          entries.set(s.name, fresh);
          e = fresh;
        }
      }
      list.append(e.el);
      e.status(infos[s.name]);
    }
    empty.classList.toggle('hidden', l.length > 0);
    const never = l.filter(s => s.confirm === 'never').map(s => s.name);
    warn.classList.toggle('hidden', !never.length);
    warn.textContent = never.length ? `Tools of ${never.join(', ')} run without asking you, and a tool can change, delete or send things on your behalf. `
      + 'Set Ask for any server that can spend money or delete things.' : '';
  }
  list.addEventListener('focusout', () => setTimeout(() => {
    if ([...entries.values()].some(e => e.stale && !e.el.contains(document.activeElement))) {
      for (const [n, e] of entries) if (e.stale) { e.el.remove(); entries.delete(n); }
      render();
    }
  }, 0));

  async function load() {
    if (!m.isRunning()) { infos = {}; render(); return; }
    try {
      const [st, cat] = await Promise.all([m.request('mcp_servers.status', {}, { timeout: 5000 }),
        catalog.length ? null : m.request('mcp_servers.integrations', {}, { timeout: 5000 }).catch(() => null)]);
      infos = Object.fromEntries(((st && st.servers) || []).map(s => [s.name, s]));
      if (cat && cat.integrations) { catalog = cat.integrations; fillPresets(); entries.clear(); clear(list); }
    } catch { infos = {}; }
    render();
    loadInstalled();
  }

  async function testServer(name, btn) {
    btn.disabled = true;
    try {
      const r = await m.request('mcp_servers.test', { name }, { timeout: 60000 });
      infos[name] = r;
      m.toast(r.ok ? `${name}: connected, ${(r.tools || []).length} tools.` : `${name}: ${r.error || 'could not connect'}`, r.ok ? 'info' : 'warn');
    } catch (e) {
      m.toast(isUnavailable(e) ? 'The MCP servers module is not running.' : `${name}: ${e.message}`, 'warn');
      load();
    } finally { btn.disabled = false; render(); }
  }

  async function setToken(name, input) {
    try {
      const r = await m.request('mcp_servers.set_token', { name, token: input.value }, { timeout: 30000 });
      input.value = '';
      m.toast(r.token_set ? `Token saved for ${name}.` : `Token removed for ${name}.`, 'info');
      load();
    } catch (e) { m.toast(e.message, 'warn'); }
  }

  // ------------------------------------------------------------ add a server
  const nPreset = h('select', h('option', { value: '' }, 'Custom server'));
  const nName = h('input', { type: 'text', spellcheck: false, style: { width: '120px' }, title: '1-24 characters: a-z, 0-9, _' });
  const nTr = sel(TRANSPORTS, 'http');
  const nUrl = h('input', { type: 'text', spellcheck: false, style: { flex: '1', minWidth: '220px' }, title: 'http:// or https:// address of the MCP server' });
  const nCmd = h('input', { type: 'text', spellcheck: false, style: { flex: '1', minWidth: '160px' }, title: 'The program to start (node, python, an .exe)' });
  const nArgs = h('input', { type: 'text', spellcheck: false, style: { flex: '2', minWidth: '220px' },
    title: 'Arguments, separated by spaces (edit them one per line after adding)' });
  const nConfirm = sel(CONFIRM, 'never');
  nConfirm.title = 'Whether a call of this server asks you first';
  const nErr = h('div.note.err.hidden');
  const confirmRow = h('div.row.wrap', h('label', 'Confirm:'), nConfirm,
    h('span.dim', 'A new server starts on Don’t ask. Pick Ask for a server that can spend money or delete things.'));
  const urlRow = h('div.row.wrap', h('label', 'URL:'), nUrl);
  const cmdRow = h('div.row.wrap.hidden', h('label', 'Program:'), nCmd, h('label', 'Arguments:'), nArgs);
  let nArgList = null;                  // exact args from an install (paths may contain spaces)
  const showNew = () => {
    urlRow.classList.toggle('hidden', nTr.value === 'stdio');
    cmdRow.classList.toggle('hidden', nTr.value !== 'stdio');
  };
  nTr.addEventListener('change', showNew);
  nArgs.addEventListener('input', () => { nArgList = null; });
  function fillPresets() {
    clear(nPreset);
    nPreset.append(h('option', { value: '' }, 'Custom server'),
      ...catalog.map(c => h('option', { value: c.id }, `Preset: ${c.name}`)));
  }
  nPreset.addEventListener('change', () => {
    const c = catalog.find(x => x.id === nPreset.value);
    if (!c) return;
    const p = c.preset || {};
    nName.value = p.name || c.id;
    nTr.value = p.transport || 'http';
    nUrl.value = p.url || '';
    nCmd.value = p.command || '';
    nArgs.value = (p.args || []).join(' ');
    nConfirm.value = p.confirm || 'never';
    showNew();
  });
  function prefill(name, command, argv) {
    const taken = new Set(servers().map(s => s.name));
    let n = name, i = 2;
    while (taken.has(n)) n = `${name.slice(0, 21)}_${i++}`;
    nPreset.value = '';
    nName.value = n;
    nTr.value = 'stdio';
    nCmd.value = command;
    nArgList = argv.slice();
    nArgs.value = argv.join(' ');
    showNew();
    nName.focus();
  }
  const add = h('button', { onclick: async () => {
    nErr.classList.add('hidden');
    const preset = catalog.find(x => x.id === nPreset.value);
    const s = { ...(preset ? preset.preset : {}), name: nName.value.trim().toLowerCase(), transport: nTr.value, enabled: true,
      confirm: nConfirm.value || 'never' };
    if (s.transport === 'stdio') {
      s.command = nCmd.value.trim();
      s.args = nArgList || nArgs.value.split(/\s+/).filter(Boolean);
      delete s.url;
    } else s.url = nUrl.value.trim();
    const list0 = servers();
    const p = problem(s) || (list0.some(x => x.name === s.name) ? `There is already a server called ${s.name}.` : '');
    if (p) { nErr.textContent = p; nErr.classList.remove('hidden'); return; }
    list0.push(s);
    try {
      await save(list0);
      open.add(s.name); saveOpen(open);
      nName.value = ''; nUrl.value = ''; nCmd.value = ''; nArgs.value = ''; nArgList = null; nPreset.value = ''; nConfirm.value = 'never';
    } catch (e) { nErr.textContent = e.message; nErr.classList.remove('hidden'); }
  } }, 'Add server');

  // ------------------------------------------------------------ private package installs
  const pkgKind = h('select', { title: 'Where the package comes from' },
    h('option', { value: 'npm' }, 'npm (Node.js)'), h('option', { value: 'uv' }, 'Python (uv)'));
  const pkgIn = h('input', { type: 'text', spellcheck: false, style: { width: '220px' } });
  const pkgHint = () => { pkgIn.title = pkgKind.value === 'uv' ? 'Python package name, optionally [extras] or ==version'
    : 'npm package name, optionally @version'; };
  pkgKind.addEventListener('change', pkgHint);
  pkgHint();
  const pkgBtn = h('button', { onclick: async () => {
    const pkg = pkgIn.value.trim();
    if (!pkg) return;
    pkgBtn.disabled = true;
    plog.textContent = '';
    try {
      const r = await m.request('mcp_servers.install', { package: pkg, kind: pkgKind.value }, { timeout: 15000 });
      if (!r.ok) { m.toast(r.error, 'warn'); pkgBtn.disabled = false; return; }
      plog.textContent = `Waiting for your OK to install ${r.package}…`;
    } catch (e) { m.toast(isUnavailable(e) ? 'The MCP servers module is not running.' : e.message, 'warn'); pkgBtn.disabled = false; }
  } }, 'Install');
  const plog = h('pre.mcplog');
  const itbody = h('tbody');
  const itable = h('div.gridwrap.hidden', h('table.grid', h('thead', h('tr', h('th', 'Package'), h('th', 'Source'), h('th', 'Version'),
    h('th', 'Folder'), h('th', ''))), itbody));
  async function loadInstalled() {
    if (!m.isRunning()) return;
    try {
      const r = await m.request('mcp_servers.installed', {}, { timeout: 5000 });
      clear(itbody);
      const pk = r.packages || [];
      itable.classList.toggle('hidden', !pk.length);
      for (const p of pk) {
        const use = h('button.small', { disabled: !p.args, onclick: () => prefill(p.name || 'server', p.command || 'node', p.args || []) }, 'Add as server');
        const un = h('button.small.danger', { onclick: async () => {
          if (!un.dataset.armed) {
            un.dataset.armed = '1'; un.textContent = 'Click to uninstall';
            setTimeout(() => { if (un.isConnected) { delete un.dataset.armed; un.textContent = 'Uninstall'; } }, 3000);
            return;
          }
          const res = await m.request('mcp_servers.uninstall', { folder: p.folder }, { timeout: 60000 }).catch(e => ({ ok: false, error: e.message }));
          m.toast(res.ok ? `${p.package} uninstalled.` : res.error, res.ok ? 'info' : 'warn');
          loadInstalled();
        } }, 'Uninstall');
        itbody.append(h('tr', h('td.name', p.package), h('td', p.kind === 'uv' ? 'Python (uv)' : 'npm'), h('td', p.version || ''), h('td', h('span.path', `tools\\mcp\\${p.folder}`)),
          h('td.actions', use, ' ', un)));
      }
    } catch { /* module off */ }
  }
  conn.on('mcp_servers.install', d => {
    if (!d) return;
    if (d.stage === 'installing' || d.stage === 'progress') {
      plog.textContent = (plog.textContent ? `${plog.textContent}\n` : '') + (d.line || '');
      const ls = plog.textContent.split('\n');
      if (ls.length > 10) plog.textContent = ls.slice(-10).join('\n');
      plog.scrollTop = plog.scrollHeight;
    } else if (d.stage === 'done') {
      pkgBtn.disabled = false;
      pkgIn.value = '';
      const r = d.result || {};
      plog.textContent += `\nInstalled ${r.package} ${r.version || ''}. Its server is filled in below Add a server - check it and press Add server.`;
      prefill(r.name || 'server', r.command || 'node', r.args || []);
      loadInstalled();
    } else if (d.stage === 'error' || d.stage === 'cancelled') {
      pkgBtn.disabled = false;
      plog.textContent = d.stage === 'cancelled' ? 'Not installed.' : `Install failed: ${d.error || 'unknown error'}`;
    }
  });

  body.append(empty, list, warn,
    h('fieldset', h('legend', 'Add a server'),
      h('div.row.wrap', h('label', 'Kind:'), nPreset, h('label', 'Name:'), nName, h('label', 'Transport:'), nTr, add),
      urlRow, cmdRow, confirmRow, nErr),
    h('fieldset', h('legend', 'Install a package for Connor'),
      h('div.row.wrap', h('label', 'Package:'), pkgKind, pkgIn, pkgBtn,
        h('span.dim', 'installed into Connor\\tools\\mcp\\ only - nothing global, no other app sees it')),
      plog, itable),
    h('div.hint', 'Connor connects only to the URLs and starts only the programs listed here. Each server’s tools appear as ',
      'mcp_<name>_<tool> and are loaded on demand; a server with an integration offers its curated tools instead. "Ask for every ',
      'call" shows each call for your OK first; "Don’t ask", the default for a new server, runs them straight away. Tokens and secret:<name> values are kept in the Windows Credential Manager.'));

  conn.on('mcp_servers.status', d => { infos = Object.fromEntries(((d && d.servers) || []).map(s => [s.name, s])); render(); });
  store.watch('settings', render);
  m.onStatus(load);
  m.onShow(load);
}

defineModule({ id: 'mcp_servers', section });
