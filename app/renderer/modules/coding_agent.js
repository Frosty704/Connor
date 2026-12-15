// Coding agent module UI: the live "coding_task" card (desktop chat + VR panel) and the Modules-tab
// section (agents with Test, projects, permission policy, the current task).
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h, clear } from '../dom.js';
import { isUnavailable } from '../ws.js';

const { str, num } = cardKit;
const ACTIVE = ['starting', 'working', 'needs_permission'];
const WORD = { starting: 'Starting', working: 'Working', needs_permission: 'Needs OK', needs_input: 'Question',
  done: 'Done', failed: 'Failed', cancelled: 'Cancelled' };
const LAMP = { starting: 'warn', working: 'on', needs_permission: 'warn', needs_input: 'warn', done: 'on', failed: 'err', cancelled: '' };
const TOOL_STAMP = { completed: 'up', failed: 'down', rejected: 'down', cancelled: 'down' };

const elapsed = d => {
  const end = d.ended_ts || Date.now() / 1000;
  const s = Math.max(0, Math.round(end - (num(d.started_ts) || end)));
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` : `${Math.floor(s / 3600)}h ${Math.floor(s / 60) % 60}m`;
};

/** One coding task: follows coding_task.update for its task_id while it runs. */
function renderCodingTask(d0, opts) {
  const conn = opts.conn || null;
  const vr = !!opts.vr;
  let d = { ...d0 };
  const root = h('div.ctask');
  let cardEl = null;
  let busy = false;
  let err = '';
  const reply = h('input', { type: 'text', spellcheck: true, title: 'Answer the agent or ask for a change (Enter sends)' });

  function render() {
    const status = str(d.status) || 'working';
    const active = ACTIVE.includes(status);
    const lamp = LAMP[status] ? `span.lamp.${LAMP[status]}` : 'span.lamp';
    const head = h('div.cthead', h(lamp), h(`span.stamp${status === 'done' ? '.up' : ['failed', 'cancelled'].includes(status) ? '.down' : ''}`, WORD[status] || status),
      h('span.ctproj', str(d.project)), h('span.sub', str(d.agent)),
      d.model || d.effort ? h('span.sub', { title: 'Model and reasoning effort of this session' },
        [str(d.model), d.effort ? `effort ${str(d.effort)}` : ''].filter(Boolean).join(' · ')) : null,
      h('span.grow'), h('span.sub.ctclock', elapsed(d)));
    const parts = [head, h('div.cttask', str(d.task))];
    if (d.permission) {
      const p = d.permission;
      parts.push(h('div.note.warn.ctperm', `Waiting for your OK: ${str(p.title)} ${p.tool ? `(${str(p.tool)})` : ''}`));
    } else if (d.ask) parts.push(askForm(d.ask));
    else if (d.question && status === 'needs_input') parts.push(h('div.note.warn.ctperm', 'The agent asked you something - reply below.'));
    const plan = Array.isArray(d.plan) ? d.plan : [];
    if (plan.length) {
      parts.push(h('ul.ctplan', plan.slice(0, vr ? 6 : 20).map(e => h(`li.${str(e.status) || 'pending'}`, h('span.ctbox'), str(e.content)))));
    }
    if (d.message) parts.push(h('div.ctmsg', str(d.message).slice(vr ? -900 : -6000)));
    else if (active) parts.push(h('div.sub.ctmsg', 'Working… the agent’s reply appears here.'));
    if (d.thoughts && !vr) parts.push(h('details.ctthink', h('summary', 'Thinking'), h('div.ctthinktext', str(d.thoughts))));
    const tools = Array.isArray(d.tools) ? d.tools : [];
    if (tools.length) {
      const shown = tools.slice(vr ? -3 : -8);
      const more = (num(d.tools_total) || tools.length) - shown.length;
      parts.push(h('div.cttools', more > 0 ? h('div.sub', `${more} earlier tool call${more === 1 ? '' : 's'}`) : null,
        shown.map(t => h('div.cttool', h(`span.stamp${TOOL_STAMP[t.status] ? `.${TOOL_STAMP[t.status]}` : ''}`, str(t.status || 'pending').replace('_', ' ')),
          h('span.sub', str(t.kind)), t.auto ? h('span.sub', { title: 'Allowed automatically by the permission policy' }, 'auto-allowed') : null,
          h('span.cttooltitle', str(t.title))))));
    }
    const files = Array.isArray(d.files) ? d.files : [];
    if (files.length) {
      const total = num(d.files_total) || files.length;
      parts.push(h('div.ctfiles', h('span.sub', `Files changed (${total}): `), h('span.path', files.slice(0, vr ? 4 : 12).join(', ')),
        total > (vr ? 4 : 12) ? h('span.sub', ' …') : null));
    }
    if (d.error) parts.push(h('div.derr', str(d.error)));
    if (err) parts.push(h('div.derr', err));
    const btns = [];
    if (conn && (active || d.ask)) btns.push(h('button.small.danger', { disabled: busy, onclick: cancel }, busy ? 'Cancelling…' : 'Cancel task'));
    if (conn && !vr && (d.running || d.resumable) && !active && !d.ask) {
      reply.disabled = busy;
      btns.push(h('div.row.ctreply', reply, h('button.small', { disabled: busy, onclick: send }, d.running ? 'Reply' : 'Continue')));
      btns.push(h('button.small', { disabled: busy, title: 'End this session so it can’t be continued', onclick: closeSession },
        'Close session'));
    }
    if (btns.length) parts.push(h('div.dbtns', btns));
    clear(root).append(...parts);
    if (cardEl) cardEl.dataset.status = status;
  }
  // the agent's question as a form (values survive the card re-rendering on every update)
  const askVals = {};
  function askForm(ask) {
    const fields = Array.isArray(ask.fields) ? ask.fields : [];
    const rows = fields.map(f => {
      const k = str(f.key);
      if (!(k in askVals) && f.default !== undefined && f.default !== null) askVals[k] = f.default;
      const set = v => { askVals[k] = v; };
      let input;
      const opts = Array.isArray(f.options) ? f.options : [];
      if (f.type === 'choice') {
        input = h('div.col', opts.map((o, i) => h('label.check', h('input', { type: 'radio', name: `ask-${d.task_id}-${k}`,
          checked: askVals[k] === o.value, disabled: vr || !conn, onchange: () => set(o.value) }), `${String.fromCharCode(65 + i)}. ${str(o.title)}`)));
      } else if (f.type === 'multi') {
        const cur = () => (Array.isArray(askVals[k]) ? askVals[k] : []);
        input = h('div.col', opts.map(o => h('label.check', h('input', { type: 'checkbox', checked: cur().includes(o.value), disabled: vr || !conn,
          onchange: e => set(e.target.checked ? [...cur(), o.value] : cur().filter(x => x !== o.value)) }), str(o.title))));
      } else if (f.type === 'boolean') {
        input = h('label.check', h('input', { type: 'checkbox', checked: !!askVals[k], disabled: vr || !conn,
          onchange: e => set(e.target.checked) }), 'Yes');
      } else {
        input = h('input', { type: f.type === 'string' ? 'text' : 'number', value: askVals[k] ?? '', disabled: vr || !conn,
          spellcheck: f.type === 'string', style: { width: '100%' },
          oninput: e => set(f.type === 'string' ? e.target.value : (e.target.value === '' ? undefined : Number(e.target.value))) });
      }
      return [h('label', `${str(f.title)}${f.required ? ' *' : ''}`, f.description ? h('div.sub', str(f.description)) : null), input];
    });
    const box = h('div.note.warn.ctask-q',
      h('div', h('b', 'The agent asks: '), h('span.ctmsg', str(ask.message))),
      fields.length ? h('div.form', ...rows.flat()) : null,
      ask.error ? h('div.derr', str(ask.error)) : null);
    if (conn && !vr) {
      box.append(h('div.dbtns', h('button.small', { disabled: busy, onclick: () => submitAsk('accept') }, 'Answer'),
        h('button.small', { disabled: busy, onclick: () => submitAsk('decline') }, 'Don’t answer')));
    } else box.append(h('div.sub', 'Answer on the desktop or tell Connor.'));
    return box;
  }
  function submitAsk(action) {
    if (!conn || busy) return;
    busy = true; err = ''; render();
    const values = {};
    for (const [k, v] of Object.entries(askVals)) if (v !== undefined && v !== '') values[k] = v;
    conn.request('coding_agent.answer', { action, values }, { timeout: 15000 })
      .then(r => { if (r && r.ok === false) err = r.message.split('\n')[0]; })
      .catch(e => { err = e.message || String(e); }).finally(() => { busy = false; render(); });
  }
  function closeSession() {
    if (!conn || busy) return;
    busy = true; err = ''; render();
    conn.request('coding_agent.close', {}, { timeout: 40000 })
      .then(r => { if (r && r.ok === false) err = r.message; else d = { ...d, running: false, resumable: false }; })
      .catch(e => { err = e.message || String(e); }).finally(() => { busy = false; render(); });
  }
  function cancel() {
    if (!conn || busy) return;
    busy = true; err = ''; render();
    conn.request('coding_agent.cancel', {}, { timeout: 15000 }).then(r => { if (r && r.ok === false) err = r.message; })
      .catch(e => { err = e.message || String(e); }).finally(() => { busy = false; render(); });
  }
  function send() {
    const text = reply.value.trim();
    if (!conn || busy || !text) return;
    busy = true; err = ''; render();
    conn.request('coding_agent.reply', { text }, { timeout: 15000 })
      .then(r => { if (r && r.ok === false) err = r.message; else reply.value = ''; })
      .catch(e => { err = e.message || String(e); }).finally(() => { busy = false; render(); });
  }
  reply.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); send(); } });
  render();

  root._bindCard = el => {
    cardEl = el;
    el.dataset.status = str(d.status);
    if (!conn || !(d.running || d.resumable)) return;
    let seen = false;
    let updates = 0;
    const offs = [];
    const gone = () => {
      if (el.isConnected) { seen = true; return false; }
      if (seen) { offs.forEach(f => f()); clearInterval(tick); return true; }
      return false;
    };
    offs.push(conn.on('coding_task.update', e => {
      if (gone() || !e || str(e.task_id) !== str(d.task_id)) return;
      updates++;
      d = { ...e };
      render();
    }));
    const tick = setInterval(() => {
      if (gone()) return;
      if (ACTIVE.includes(str(d.status))) { const c = root.querySelector('.ctclock'); if (c) c.textContent = elapsed(d); }
    }, 1000);
    // replayed after a restart: the task is gone
    Promise.resolve(conn.request('coding_agent.status', {}, { timeout: 8000 })).then(s => {
      const cur = s && s.task;
      if (updates || (cur && str(cur.task_id) === str(d.task_id))) return;
      d = { ...d, running: false, ...(ACTIVE.includes(str(d.status)) ? { status: 'cancelled', error: d.error || 'Stopped - Connor restarted.' } : {}) };
      render();
    }).catch(() => {});
  };
  return { title: `Coding · ${str(d.project) || 'task'}`, body: root, dataset: d.task_id ? { task: str(d.task_id) } : null };
}

// ------------------------------------------------------------------ module section
const lines = t => String(t || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
const NAME_RE = /^[\w][\w .+-]{0,39}$/;

function section(body, m) {
  const { store, conn } = m;
  const bridge = (m.ctx && m.ctx.bridge) || window.connor || null;
  const P = 'modules.coding_agent';
  const get = k => JSON.parse(JSON.stringify(store.get(`${P}.${k}`) ?? null));
  const patch = (k, v) => store.patch(`${P}.${k}`, v).catch(e => m.toast(e.message, 'err'));
  const tests = {};                                  // agent name -> last test result
  const optsCache = {};                              // agent name -> coding_agent.options reply

  // Default model + effort of one agent: dropdowns filled from the agent's own option list.
  const autoLoaded = new Set();                      // agents whose remembered list was asked for
  function modelRow(a, upd) {
    const o = optsCache[a.name];
    if (!o && m.isRunning() && !autoLoaded.has(a.name)) {
      // after a restart: fill the dropdowns from the list Connor remembered (never starts the agent)
      autoLoaded.add(a.name);
      m.request('coding_agent.options', { agent: a.name, cached_only: true }, { timeout: 10000 })
        .then(r => { if (r && r.ok) { optsCache[a.name] = r; renderAgents(); } })
        .catch(() => { autoLoaded.delete(a.name); });
    }
    const fill = (sel, choices, cur) => {
      clear(sel).append(h('option', { value: '' }, 'Agent default'));
      for (const c of choices || []) sel.append(h('option', { value: c.value }, c.name));
      if (cur && !(choices || []).some(c => c.value === cur)) {
        sel.append(h('option', { value: cur }, choices && choices.length ? `${cur} (not offered)` : cur));   // list not loaded yet: just the saved value
      }
      sel.value = cur || '';
    };
    const model = h('select', { style: { minWidth: '220px' }, disabled: !o });
    const effort = h('select', { style: { minWidth: '110px' }, disabled: !o });
    fill(model, o && o.model && o.model.choices, a.model);
    fill(effort, o && o.effort && o.effort.choices, a.effort);
    const note = h('span.dim', o ? (o.live ? 'from the running task' : '') : 'Load the list from the agent first.');
    const load = h('button.small', { disabled: !m.isRunning(), onclick: async () => {
      load.disabled = true; note.textContent = 'Asking the agent (opens and deletes a short session, no task)…';
      try {
        const r = await m.request('coding_agent.options', { agent: a.name, refresh: true }, { timeout: 120000 });
        if (!r.ok) throw new Error(r.error || 'no answer');
        optsCache[a.name] = r; renderAgents();
      } catch (e) { note.textContent = isUnavailable(e) ? 'The module is not running.' : e.message; load.disabled = false; }
    } }, o ? 'Reload' : 'Load models');
    model.addEventListener('change', async () => {
      const v = model.value;
      upd(x => { x.model = v; });
      if (!v) return;
      try {                                        // effort levels depend on the model
        const r = await m.request('coding_agent.options', { agent: a.name, model: v }, { timeout: 120000 });
        if (r.ok && r.effort) {
          optsCache[a.name] = { ...(optsCache[a.name] || {}), effort: r.effort };
          if (a.effort && !r.effort.choices.some(c => c.value === a.effort)) upd(x => { x.effort = ''; });
          renderAgents();
        }
      } catch { /* keep the old list */ }
    });
    effort.addEventListener('change', () => upd(x => { x.effort = effort.value; }));
    return [h('label', 'Model:'), h('div.row.wrap', model, h('label', 'Effort:'), effort, load, note)];
  }

  // ---------------------------------------------------------- agents
  const agentsBox = h('div.calist');
  function renderAgents() {
    const agents = get('agents') || [];
    const def = get('default_agent') || '';
    clear(agentsBox);
    if (!agents.length) agentsBox.append(h('div.dim', 'No agent yet - add one below.'));
    agents.forEach((a, i) => {
      const upd = fn => { const l = get('agents') || []; fn(l[i]); patch('agents', l); };
      const cmd = h('input', { type: 'text', value: a.command, spellcheck: false, style: { flex: '1' },
        title: 'The agent program (an .exe, or node / python with a script). PowerShell scripts are not allowed.' });
      cmd.addEventListener('change', () => { if (cmd.value.trim()) upd(x => { x.command = cmd.value.trim(); }); });
      const browse = bridge && bridge.openFile ? h('button.small', { onclick: async () => {
        const p = await bridge.openFile([{ name: 'Programs', extensions: ['exe', 'cmd', 'bat', 'com'] }], { title: 'Choose the coding agent program' });
        if (p) { cmd.value = p; upd(x => { x.command = p; }); }
      } }, 'Browse…') : null;
      const args = h('textarea', { rows: 2, spellcheck: false, title: 'One argument per line (for example the agent’s ACP subcommand)' }, (a.args || []).join('\n'));
      args.addEventListener('change', () => upd(x => { x.args = lines(args.value); }));
      const env = h('textarea', { rows: 1, spellcheck: false, title: 'KEY=value per line; secret:<name> reads the value from the Credential Manager' },
        Object.entries(a.env || {}).map(([k, v]) => `${k}=${v}`).join('\n'));
      env.addEventListener('change', () => {
        const out = {};
        for (const l of lines(env.value)) { const j = l.indexOf('='); if (j > 0) out[l.slice(0, j).trim()] = l.slice(j + 1).trim(); }
        upd(x => { x.env = out; });
      });
      const on = h('input', { type: 'checkbox', checked: a.enabled !== false });
      on.addEventListener('change', () => upd(x => { x.enabled = on.checked; }));
      const isDef = def ? def === a.name : i === 0;
      const defBtn = h('label.check', h('input', { type: 'radio', name: 'ca-def-agent', checked: isDef, onchange: () => patch('default_agent', a.name) }), 'Default');
      const res = h('div.sub.catest');
      const showTest = r => {
        if (!r) { res.textContent = ''; return; }
        if (!r.ok) { res.className = 'note err catest'; res.textContent = `Test failed: ${r.error || 'no answer'}${r.log && r.log.length ? ` - ${r.log[r.log.length - 1]}` : ''}`; return; }
        const info = r.agent_info || {};
        const caps = r.capabilities || {};
        res.className = 'sub catest';
        res.textContent = [`${info.title || info.name || 'agent'} ${info.version || ''}`.trim(), `ACP v${r.protocol_version}`,
          r.auth_methods && r.auth_methods.length ? `login: ${r.auth_methods.map(x => x.name || x.id).join(', ')}` : 'no login methods',
          caps.load_session ? 'can resume sessions' : 'no session resume'].join(' · ');
      };
      showTest(tests[a.name]);
      const test = h('button.small', { disabled: !m.isRunning(), onclick: async () => {
        test.disabled = true;
        res.className = 'sub catest'; res.textContent = 'Starting the agent (no task is sent)…';
        try { tests[a.name] = await m.request('coding_agent.test', { agent: a.name }, { timeout: 90000 }); showTest(tests[a.name]); }
        catch (e) { res.className = 'note err catest'; res.textContent = isUnavailable(e) ? 'The module is not running.' : e.message; }
        finally { test.disabled = !m.isRunning(); }
      } }, 'Test');
      const rm = h('button.small.danger', { onclick: () => {
        if (!rm.dataset.armed) { rm.dataset.armed = '1'; rm.textContent = 'Click to remove'; setTimeout(() => { if (rm.isConnected) { delete rm.dataset.armed; rm.textContent = 'Remove'; } }, 3000); return; }
        const l = get('agents') || []; l.splice(i, 1); patch('agents', l);
      } }, 'Remove');
      agentsBox.append(h('fieldset.caitem', h('legend', a.name),
        h('div.form', h('label', 'Program:'), h('div.row', cmd, browse), h('label', 'Arguments:'), args,
          h('label', 'Environment:'), env, ...modelRow(a, upd),
          h('label', ''), h('div.row', h('label.check', on, 'Enabled'), defBtn, h('span.grow'), test, rm)),
        res));
    });
  }
  const aName = h('input', { type: 'text', style: { width: '140px' }, title: 'A name for this agent' });
  const aCmd = h('input', { type: 'text', spellcheck: false, style: { flex: '1', minWidth: '200px' }, title: 'The agent program' });
  const aArgs = h('input', { type: 'text', spellcheck: false, style: { width: '160px' }, title: 'Arguments, separated by spaces' });
  const aErr = h('div.note.err.hidden');
  const aBrowse = bridge && bridge.openFile ? h('button.small', { onclick: async () => {
    const p = await bridge.openFile([{ name: 'Programs', extensions: ['exe', 'cmd', 'bat', 'com'] }], { title: 'Choose the coding agent program' });
    if (p) aCmd.value = p;
  } }, 'Browse…') : null;
  const addAgent = h('button', { onclick: () => {
    aErr.classList.add('hidden');
    const name = aName.value.trim(); const command = aCmd.value.trim();
    const l = get('agents') || [];
    const bad = !NAME_RE.test(name) ? 'Name: 1-40 letters, digits, spaces and . + - _.' : !command ? 'Choose the agent program.'
      : /\.ps1$/i.test(command) ? 'PowerShell scripts can’t be started; choose the program itself.'
        : l.some(x => x.name.toLowerCase() === name.toLowerCase()) ? `There is already an agent called ${name}.` : '';
    if (bad) { aErr.textContent = bad; aErr.classList.remove('hidden'); return; }
    l.push({ name, command, args: aArgs.value.split(/\s+/).filter(Boolean), env: {}, enabled: true });
    patch('agents', l); aName.value = aCmd.value = aArgs.value = '';
  } }, 'Add agent');

  // ---------------------------------------------------------- projects
  const projTbody = h('tbody');
  function renderProjects() {
    const projects = get('projects') || [];
    const def = get('default_project') || '';
    clear(projTbody);
    if (!projects.length) projTbody.append(h('tr', h('td', { colspan: 4, class: 'dim' }, 'No projects yet - add the folders the agent may work in.')));
    projects.forEach((p, i) => {
      const rm = h('button.small.danger', { onclick: () => {
        if (!rm.dataset.armed) { rm.dataset.armed = '1'; rm.textContent = 'Click to remove'; setTimeout(() => { if (rm.isConnected) { delete rm.dataset.armed; rm.textContent = 'Remove'; } }, 3000); return; }
        const l = get('projects') || []; l.splice(i, 1); patch('projects', l);
      } }, 'Remove');
      projTbody.append(h('tr', h('td.name', p.name), h('td', h('span.path', p.path)),
        h('td', h('label.check', h('input', { type: 'radio', name: 'ca-def-proj', checked: def ? def === p.name : projects.length === 1,
          onchange: () => patch('default_project', p.name) }), 'Default')), h('td.actions', rm)));
    });
  }
  const pName = h('input', { type: 'text', style: { width: '140px' }, title: 'How you call this project (Connor matches it by sound)' });
  const pPath = h('input', { type: 'text', spellcheck: false, style: { flex: '1', minWidth: '220px' }, title: 'The project folder' });
  const pErr = h('div.note.err.hidden');
  const pBrowse = bridge && bridge.openFile ? h('button.small', { onclick: async () => {
    const p = await bridge.openFile([], { directory: true, title: 'Choose the project folder' });
    if (p) { pPath.value = p; if (!pName.value.trim()) pName.value = p.split(/[\\/]/).filter(Boolean).pop() || ''; }
  } }, 'Browse…') : null;
  const addProj = h('button', { onclick: () => {
    pErr.classList.add('hidden');
    const name = pName.value.trim(); const path = pPath.value.trim();
    const l = get('projects') || [];
    const bad = !NAME_RE.test(name) ? 'Name: 1-40 letters, digits, spaces and . + - _.' : !/^([A-Za-z]:[\\/]|\\\\|\/)/.test(path)
      ? 'Choose the project folder (an absolute path).' : l.some(x => x.name.toLowerCase() === name.toLowerCase()) ? `There is already a project called ${name}.` : '';
    if (bad) { pErr.textContent = bad; pErr.classList.remove('hidden'); return; }
    l.push({ name, path }); patch('projects', l); pName.value = pPath.value = '';
  } }, 'Add project');

  // ---------------------------------------------------------- policy + current task
  const policy = h('select', h('option', { value: 'ask' }, 'Ask for every permission'),
    h('option', { value: 'allow_reads' }, 'Allow reading and searching, ask for the rest'),
    h('option', { value: 'allow_all' }, 'Allow everything automatically'));
  const policyWarn = h('div.note.warn.hidden', 'Every edit, command, delete and move the agent asks for is allowed without asking you. ',
    'Each one is still listed on the task card. Use it only for projects you can restore (for example with git).');
  const showPolicyWarn = () => policyWarn.classList.toggle('hidden', policy.value !== 'allow_all');
  policy.addEventListener('change', showPolicyWarn);
  m.bind(policy, 'permission_policy');
  const limit = h('input', { type: 'number', min: 5, max: 600, style: { width: '70px' } });
  m.bind(limit, 'max_session_minutes', { parse: v => { const n = Math.round(+v); return n >= 5 && n <= 600 ? n : undefined; } });
  const cur = h('div.row');
  let loadGen = 0;
  async function loadStatus() {
    const gen = ++loadGen;
    if (!m.isRunning()) { clear(cur).append(h('span.dim', 'Module off.')); return; }
    try {
      const s = await m.request('coding_agent.status', {}, { timeout: 5000 });
      if (gen !== loadGen) return;                   // a newer load is on its way
      clear(cur);
      const t = s && s.task;
      if (!t) { cur.append(h('span.dim', 'No current task.')); return; }
      const active = ACTIVE.includes(t.status);
      cur.append(h(`span.lamp${LAMP[t.status] ? `.${LAMP[t.status]}` : ''}`), h('span', { style: { whiteSpace: 'nowrap' } }, `${WORD[t.status] || t.status} · ${t.project}`),
        h('span.dim', { style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: '0', flex: '1' } }, str(t.task)),
        ...(active ? [h('button.small.danger', { onclick: () => m.request('coding_agent.cancel', {}, { timeout: 15000 }).then(loadStatus).catch(e => m.toast(e.message, 'warn')) }, 'Cancel')] : []));
    } catch { if (gen === loadGen) clear(cur).append(h('span.dim', 'Unavailable.')); }
  }

  body.append(
    h('fieldset', h('legend', 'Agents'), agentsBox,
      h('div.row.wrap', h('label', 'Name:'), aName, h('label', 'Program:'), aCmd, aBrowse, h('label', 'Arguments:'), aArgs, addAgent), aErr,
      h('div.hint', 'Any agent that speaks the Agent Client Protocol over stdio. Test only starts it and asks what it supports - it never sends a task. ',
        'Log in to the agent with its own tools first; Connor never logs in for you.')),
    h('fieldset', h('legend', 'Projects'),
      h('div.gridwrap', h('table.grid', h('thead', h('tr', h('th', 'Name'), h('th', 'Folder'), h('th', ''), h('th', ''))), projTbody)),
      h('div.row.wrap', { style: { marginTop: '6px' } }, h('label', 'Name:'), pName, h('label', 'Folder:'), pPath, pBrowse, addProj), pErr),
    h('fieldset', h('legend', 'Permissions and limits'),
      h('div.form', h('label', 'Permissions:'), h('div.col', policy, policyWarn),
        h('label', 'Time limit:'), h('div.row', limit, h('span.dim', 'minutes per run, then it is cancelled; a follow-up starts afresh')),
        h('label', 'Current task:'), cur)),
    h('div.hint', 'Permissions is the only confirmation setting for the agent’s requests. Starting a task asks unless Permissions is Allow all, and deleting a task’s session always asks. ',
      'A question waits as long as Ask waits in the General tab (Confirmations). ',
      'Speech covers the start, questions and the end of a task, not every plan step. ',
      'A task runs in the project folder. Connor passes none of its own MCP servers (the agent keeps its own configuration). ',
      'The agent decides which actions need permission; with "Allow reading and searching", only edits, commands, deletes and moves come to you.'));

  store.watch('settings', () => { renderAgents(); renderProjects(); showPolicyWarn(); });
  let lastSeen = '';
  conn.on('coding_task.update', d => {
    const key = `${d && d.task_id}:${d && d.status}`;
    if (key !== lastSeen) { lastSeen = key; loadStatus(); }
  });
  m.onStatus(() => { renderAgents(); loadStatus(); });
  m.onShow(loadStatus);
}

defineModule({
  id: 'coding_agent',
  section,
  cards: { coding_task: renderCodingTask },
  cardOpts: { coding_task: { label: 'coding' } },
});
