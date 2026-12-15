// Hermes module UI: the live "hermes_task" card (desktop chat + VR panel) and the Modules-tab
// section (connection, the model, the terminal option, permissions, what Hermes may reach in Connor).
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h, clear } from '../dom.js';

const { str, num } = cardKit;
const ACTIVE = ['starting', 'working', 'needs_permission'];
const WORD = { starting: 'Starting', working: 'Working', needs_permission: 'Needs OK', done: 'Done',
  failed: 'Failed', cancelled: 'Cancelled', unknown: 'Unknown' };
const LAMP = { starting: 'warn', working: 'on', needs_permission: 'warn', done: 'on', failed: 'err', cancelled: '', unknown: 'err' };
const TOOL_STAMP = { completed: 'up', failed: 'down', rejected: 'down', cancelled: 'down' };

const elapsed = d => {
  const end = d.ended_ts || Date.now() / 1000;
  const s = Math.max(0, Math.round(end - (num(d.started_ts) || end)));
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` : `${Math.floor(s / 3600)}h ${Math.floor(s / 60) % 60}m`;
};

/** One Hermes request: follows hermes_task.update for its task_id while it runs. */
function renderHermesTask(d0, opts) {
  const conn = opts.conn || null;
  const vr = !!opts.vr;
  let d = { ...d0 };
  const root = h('div.ctask');
  let cardEl = null;
  let busy = false;
  let err = '';

  function render() {
    const status = str(d.status) || 'working';
    const active = ACTIVE.includes(status);
    const lamp = LAMP[status] ? `span.lamp.${LAMP[status]}` : 'span.lamp';
    const stamp = status === 'done' ? 'span.stamp.up' : ['failed', 'cancelled', 'unknown'].includes(status) ? 'span.stamp.down' : 'span.stamp';
    const parts = [h('div.cthead', h(lamp), h(stamp, WORD[status] || status),
      h('span.grow'), h('span.sub.ctclock', elapsed(d))), h('div.cttask', str(d.task))];
    if (d.permission) {
      const p = d.permission;
      parts.push(h('div.note.warn.ctperm', `Waiting for your OK: ${str(p.title)} ${p.tool ? `(${str(p.tool)})` : ''}`));
    }
    if (d.message) parts.push(h('div.ctmsg', str(d.message).slice(vr ? -900 : -6000)));
    else if (active) parts.push(h('div.sub.ctmsg', 'Working… the reply appears here.'));
    const tools = Array.isArray(d.tools) ? d.tools : [];
    if (tools.length) {
      const shown = tools.slice(vr ? -3 : -8);
      const more = (num(d.tools_total) || tools.length) - shown.length;
      parts.push(h('div.cttools', more > 0 ? h('div.sub', `${more} earlier tool call${more === 1 ? '' : 's'}`) : null,
        shown.map(t => h('div.cttool', h(`span.stamp${TOOL_STAMP[t.status] ? `.${TOOL_STAMP[t.status]}` : ''}`, str(t.status || 'pending').replace('_', ' ')),
          h('span.sub', str(t.kind)), t.auto ? h('span.sub', { title: 'Allowed automatically by the permission setting' }, 'auto-allowed') : null,
          h('span.cttooltitle', str(t.title))))));
    }
    if (d.error) parts.push(h('div.derr', str(d.error)));
    if (err) parts.push(h('div.derr', err));
    const btns = [];
    if (conn && active) btns.push(h('button.small.danger', { disabled: busy, onclick: cancel }, busy ? 'Cancelling…' : 'Cancel'));
    if (conn && !vr && status === 'unknown') {
      btns.push(h('button.small', { disabled: busy, title: 'The lost job is not sent again', onclick: newSession }, 'New session'));
    }
    if (btns.length) parts.push(h('div.dbtns', btns));
    clear(root).append(...parts);
    if (cardEl) cardEl.dataset.status = status;
  }
  function act(cmd, data, done) {
    if (!conn || busy) return;
    busy = true; err = ''; render();
    conn.request(cmd, data, { timeout: 15000 })
      .then(r => { if (r && r.ok === false) err = r.message; else if (done) done(); })
      .catch(e => { err = e.message || String(e); }).finally(() => { busy = false; render(); });
  }
  const cancel = () => act('hermes.cancel', {});
  const newSession = () => act('hermes.new_session', {}, () => { d = { ...d, error: 'The next request starts a new session.' }; });
  render();

  root._bindCard = el => {
    cardEl = el;
    el.dataset.status = str(d.status);
    if (!conn || !ACTIVE.includes(str(d.status))) return;
    let seen = false;
    let updates = 0;
    const offs = [];
    const gone = () => {
      if (el.isConnected) { seen = true; return false; }
      if (seen) { offs.forEach(f => f()); clearInterval(tick); return true; }
      return false;
    };
    offs.push(conn.on('hermes_task.update', e => {
      if (gone() || !e || str(e.task_id) !== str(d.task_id)) return;
      updates++;
      d = { ...e };
      render();
    }));
    const tick = setInterval(() => {
      if (gone()) return;
      if (ACTIVE.includes(str(d.status))) { const c = root.querySelector('.ctclock'); if (c) c.textContent = elapsed(d); }
    }, 1000);
    // replayed after a restart: the request is gone
    Promise.resolve(conn.request('hermes.status', {}, { timeout: 8000 })).then(s => {
      const cur = s && s.task;
      if (updates || (cur && str(cur.task_id) === str(d.task_id))) return;
      d = { ...d, running: false, status: 'cancelled', error: d.error || 'Stopped - Connor restarted.' };
      render();
    }).catch(() => {});
  };
  return { title: 'Hermes', body: root, dataset: d.task_id ? { task: str(d.task_id) } : null };
}

// ------------------------------------------------------------------ module section
function section(body, m) {
  const { conn, store } = m;
  const state = h('div.row');
  const note = h('span.dim');

  // ---------------------------------------------------------- the model
  const MODEL = 'modules.hermes.default_model';
  const modelSel = h('select', { style: { minWidth: '260px' } });
  const modelNow = h('span');
  const modelNote = h('span.dim');
  let modelList = [];
  function fillModels() {
    const cur = String(store.get(MODEL) || '');
    clear(modelSel).append(h('option', { value: '' }, 'Hermes’s own setting'));
    for (const c of modelList) modelSel.append(h('option', { value: str(c.value) }, str(c.name)));
    if (cur && !modelList.some(c => c.value === cur)) {
      modelSel.append(h('option', { value: cur }, modelList.length ? `${cur} (not offered now)` : cur));
    }
    modelSel.value = cur;
  }
  async function loadModels(refresh) {
    if (!m.isRunning()) return;
    try {
      const r = await m.request('hermes.models', { refresh }, { timeout: refresh ? 120000 : 8000 });
      modelList = Array.isArray(r.choices) ? r.choices : [];
      modelNote.textContent = r.problem || (modelList.length ? '' : 'Load the list from Hermes first.');
      fillModels();
    } catch (e) { modelNote.textContent = e.message; }
  }
  modelSel.addEventListener('change', () => {
    store.patch(MODEL, modelSel.value).catch(e => m.toast(e.message, 'err'));
  });
  const modelLoad = h('button.small', { title: 'Opens the session a request would use. Nothing is sent to a model.', onclick: async () => {
    modelLoad.disabled = true; modelNote.textContent = 'Asking Hermes…';
    await loadModels(true);
    modelLoad.disabled = false;
    load();
  } }, 'Load models');
  function showModel(s) {
    modelNow.textContent = !s.model ? 'Not known until a session has been open.'
      : s.model_live ? `Now on ${s.model}` : `Last seen on ${s.model}`;
    if (s.default_model && s.default_model_offered === false) modelNote.textContent = 'Hermes doesn’t offer the saved model now, so it uses its own setting.';
  }

  async function load() {
    if (!m.isRunning()) { clear(state).append(h('span.dim', 'Module off.')); modelNow.textContent = ''; return; }
    try {
      const s = await m.request('hermes.status', {}, { timeout: 5000 });
      const word = !s.gateway_running ? (s.problem || 'Hermes isn’t running. Connor doesn’t start it.')
        : s.lost ? 'A job was lost in a Hermes restart. Start a new session.' : s.connected ? 'Connected' : 'Ready, connects on the first request';
      const led = !s.installed ? 'err' : (!s.gateway_running || s.lost) ? 'warn' : 'on';
      clear(state).append(h(`span.lamp.${led}`), h('span', word));
      showModel(s);
    } catch { clear(state).append(h('span.dim', 'Unavailable.')); }
  }
  const check = h('button.small', { onclick: async () => {
    check.disabled = true; note.textContent = 'Checking…';
    try { note.textContent = (await m.request('hermes.check', {}, { timeout: 30000 })).message; }
    catch (e) { note.textContent = e.message; }
    check.disabled = false; load();
  } }, 'Check');
  const fresh = h('button.small', { title: 'The next request starts on a clean session. Nothing is sent again.', onclick: async () => {
    try { note.textContent = (await m.request('hermes.new_session', {}, { timeout: 15000 })).message; }
    catch (e) { note.textContent = e.message; }
    load();
  } }, 'New session');

  // ---------------------------------------------------------- terminal and code
  const terminal = h('input', { type: 'checkbox' });
  m.bind(terminal, 'allow_terminal');
  const browser = h('input', { type: 'checkbox' });
  m.bind(browser, 'allow_browser');
  const browserWhy = h('span.dim.hidden', 'Off while Terminal and code is off.');
  const showBrowser = () => {
    browser.disabled = !terminal.checked;
    browserWhy.classList.toggle('hidden', terminal.checked);
  };
  terminal.addEventListener('change', showBrowser);

  // ---------------------------------------------------------- permissions
  const policy = h('select', h('option', { value: 'ask' }, 'Ask for every permission'),
    h('option', { value: 'allow_reads' }, 'Allow reading and searching, ask for the rest'),
    h('option', { value: 'allow_all' }, 'Allow everything automatically'));
  m.bind(policy, 'permission_policy');

  // ---------------------------------------------------------- Hermes -> Connor
  const connectBox = h('div.col');
  async function showConnect() {
    clear(connectBox);
    if (!m.isRunning()) { connectBox.append(h('span.dim', 'Module off.')); return; }
    let plan;
    try { plan = await m.request('hermes.connect_plan', {}, { timeout: 8000 }); }
    catch { connectBox.append(h('span.dim', 'Unavailable.')); return; }
    if (plan.connected) {
      connectBox.append(h('div.row', h('span.lamp.on'), h('span', plan.profile
        ? `Connected: every session of the profile ${plan.profile} can reach Connor.` : 'Connected: every Hermes session can reach Connor.')));
      return;
    }
    const start = h('button.small', { onclick: () => {
      clear(connectBox).append(h('div.note.warn', plan.what),
        h('div.path', plan.command),
        h('div.dbtns', add, h('button.small', { onclick: showConnect }, 'Cancel')));
    } }, 'Connect Hermes to Connor');
    const add = h('button.small', { onclick: async () => {
      add.disabled = true; add.textContent = 'Adding…';
      try {
        const r = await m.request('hermes.connect', { confirmed: true }, { timeout: 130000 });
        m.toast(r.message, r.ok ? 'info' : 'warn');
      } catch (e) { m.toast(e.message, 'warn'); }
      showConnect();
    } }, 'Add it to Hermes');
    connectBox.append(h('div.row', start),
      h('div.hint', 'Requests Connor sends already reach Connor without this. It is for Hermes sessions Connor didn’t start.'));
  }

  body.append(
    h('fieldset', h('legend', 'Connection'),
      state, h('div.row', { style: { marginTop: '6px' } }, check, fresh, note),
      h('div.hint', 'Connor only attaches to a running Hermes. It never starts or restarts Hermes. The folder, the profile and the wait are in the Advanced tab.')),
    h('fieldset', h('legend', 'Model'),
      h('div.form', h('label', 'Default model:'), h('div.row.wrap', modelSel, modelLoad, modelNote)),
      h('div.row', { style: { marginTop: '6px' } }, modelNow),
      h('div.hint', 'It stays until you change it, here or by asking Connor, and applies from the next request.'),
      h('div.hint', 'Hermes’s own setting leaves the model alone. A session already moved to another model stays on it until its next new session.'),
      h('div.hint', 'Hermes asks first about some models. Connor always puts that to you.')),
    h('fieldset', h('legend', 'Terminal and code'),
      h('label.check', terminal, 'Let Hermes run shell commands and code when Connor asks it'),
      h('div.hint', 'Off: Hermes can’t run shell commands or code when Connor asks it. It can still search the web and read pages.'),
      h('div.hint', 'On: it can, and a misheard request or a hidden instruction in a web page could run commands as you, and Connor can’t ask you first.'),
      h('div.row', { style: { marginTop: '6px' } }, h('label.check', browser, 'Let Hermes drive a real browser when Connor asks it'), browserWhy),
      h('div.hint', 'Needs Terminal and code on. Hermes’s browser tool runs Python on this PC, not only in the page, so Hermes offers it only alongside its terminal. Browsing without a shell isn’t possible here.'),
      h('div.hint', 'On: it can use websites, including logged-in ones if you set that up. A hidden instruction on a page could use those accounts or run code as you, and Connor can’t ask you first.'),
      h('div.hint', 'A change applies from the next request, on a new session, with no Hermes restart. Your other Hermes sessions keep their own settings.')),
    h('fieldset', h('legend', 'Permissions and limits'),
      h('div.form', h('label', 'Permissions:'), policy), m.form(['save_folder', 'notes', 'time_limit_minutes']),
      h('div.hint', 'Permissions is the only confirmation setting for what Hermes asks to do, such as the edits it asks about. Shell commands aren’t asked here. '
        + 'Hermes asking Connor to set a reminder or use a tool that changes something asks unless Permissions is Allow all, and a model switch Hermes wants confirmed always asks. '
        + 'A question waits as long as Ask waits in the General tab (Confirmations). Separate from the coding agent’s setting.')),
    h('fieldset', h('legend', 'Hermes to Connor'), m.form(['bridge_tools']), connectBox));

  m.onStatus(() => { load(); showConnect(); });
  m.onShow(() => { load(); showConnect(); showBrowser(); loadModels(false); });
  m.store.watch('settings', () => { load(); showConnect(); showBrowser(); fillModels(); });   // the profile decides what Connect would change
  conn.on('hermes_task.update', () => load());
  fillModels();
  load(); showConnect(); loadModels(false);
}

defineModule({
  id: 'hermes',
  section,
  cards: { hermes_task: renderHermesTask },
  cardOpts: { hermes_task: { label: 'Hermes' } },
});
