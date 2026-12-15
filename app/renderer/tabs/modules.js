// Modules tab: one collapsible section per optional feature (connor/modules).
// Heading row: ▸/▾ toggle, name, LED + status text, Enabled checkbox. Body: description,
// requirements / errors, keys it uses, then the module's own settings UI (its section()
// renderer from app/renderer/modules/<id>.js, else a generic form from its settings schema).
// Open/closed state is remembered per module (localStorage).
// Toolbar: install a user module (folder / .zip, checked first, confirmed in the core), have the
// coding agent create one, open the modules folder, rescan. User modules get Reload / Remove.
import { h, clear } from '../dom.js';
import { bindSetting } from '../store.js';
import { isUnavailable } from '../ws.js';
import { moduleDef } from '../modules/index.js';
import { schemaForm, control } from '../modules/form.js';

const LS_OPEN = 'connor.modules.open';
const loadOpen = () => { try { return JSON.parse(localStorage.getItem(LS_OPEN) || '{}') || {}; } catch { return {}; } };
const saveOpen = o => { try { localStorage.setItem(LS_OPEN, JSON.stringify(o)); } catch { /* ignore */ } };

export function lampClass(st) {
  const led = st && st.led;
  return 'lamp' + (led === 'on' ? ' on' : led === 'warn' ? ' warn' : led === 'err' ? ' err' : '');
}

export default {
  id: 'modules',
  label: 'Modules',

  mount(page, ctx) {
    const { conn, store } = ctx;
    page.classList.add('page-scroll');
    const open = loadOpen();
    const sections = new Map();       // id -> section record
    const list = h('div.modlist');
    const empty = h('div.unavailable', 'Module list unavailable (core not connected).');
    const tools = toolbar(ctx);
    page.append(
      h('div.hint.modintro',
        'Optional features. Turning a module off removes its tools, prompt text, cards and background work right away; ',
        'its settings are kept and nothing is uninstalled.'),
      tools.el, empty, list);

    function makeSection(m) {
      const id = m.id;
      const tw = h('span.modtw', '▸');
      const lamp = h('span.lamp');
      const stat = h('span.modstat');
      const en = h('input', { type: 'checkbox', title: 'Turn this module on or off' });
      const enLabel = h('label.check.modenable', { onclick: e => e.stopPropagation() }, en, 'Enabled');
      const name = h('span.modname', m.name || id);
      const ver = h('span.modver', m.version ? `v${m.version}` : '');
      const kind = h('span.modkind');
      const head = h('div.modhead', { role: 'button', tabindex: 0, title: 'Show / hide settings' },
        tw, name, ver, kind, h('span.grow'), lamp, stat, enLabel);
      const desc = h('div.moddesc');
      const problems = h('div.note.err.hidden');
      const keys = h('div.modkeys.hidden');
      const ui = h('div.modui');
      const foot = h('div.hint.modfoot');
      const actions = h('div.row.modactions.hidden');
      const body = h('div.modbody', desc, problems, actions, keys, ui, foot);
      const el = h('div.modsec', { dataset: { mod: id } }, head, body);
      const rec = { id, el, head, body, tw, lamp, stat, en, desc, problems, keys, ui, foot, kind, ver, actions, info: m, built: false,
        statusFns: new Set(), infoFns: new Set(), showFns: new Set() };
      buildActions(rec);

      const toggle = () => { open[id] = !open[id]; saveOpen(open); applyOpen(rec); };
      head.addEventListener('click', toggle);
      head.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
      en.addEventListener('change', async () => {
        const want = en.checked;
        en.disabled = true;
        stat.textContent = want ? 'Starting…' : 'Stopping…';
        try {
          const r = await conn.request(want ? 'modules.enable' : 'modules.disable', { id }, { timeout: 30000 });
          if (r && r.id) update(r);
          if (want && r && !r.running) ctx.toast(`${m.name || id}: ${(r.missing && r.missing[0]) || (r.status && r.status.detail) || 'could not start'}`, 'warn');
        } catch (e) {
          ctx.toast(isUnavailable(e) ? 'Core not connected - module not changed.' : e.message, 'err');
          en.checked = !want;
        } finally {
          en.disabled = false;
          store.refreshModules();
        }
      });
      return rec;
    }

    function applyOpen(rec) {
      const on = !!open[rec.id];
      rec.tw.textContent = on ? '▾' : '▸';
      rec.body.classList.toggle('hidden', !on);
      rec.el.classList.toggle('open', on);
      if (on && !rec.built) build(rec);
      if (on) rec.showFns.forEach(fn => { try { fn(); } catch (e) { console.error(e); } });
    }

    /** The module UI is built on first open (cheap tab mount, lazy device lists etc.). */
    function build(rec) {
      rec.built = true;
      const def = moduleDef(rec.id);
      const mctx = sectionCtx(rec);
      clear(rec.ui);
      try {
        if (def && def.section) def.section(rec.ui, mctx);
        else {
          const f = schemaForm(mctx);
          rec.ui.append(f || h('div.dim', 'No settings.'));
        }
      } catch (e) {
        console.error(`module section ${rec.id} failed`, e);
        rec.ui.append(h('div.note.err', `This section failed to load: ${e.message}`));
      }
    }

    /** Reload / Remove for user modules (two clicks to remove, like elsewhere). */
    function buildActions(rec) {
      const reload = h('button.small', { onclick: async e => {
        e.stopPropagation();
        reload.disabled = true;
        try {
          const r = await conn.request('modules.reload', { id: rec.id }, { timeout: 120000 });
          ctx.toast(r.ok ? `${rec.info.name || rec.id} reloaded.` : `Reload failed: ${r.error}`, r.ok ? 'info' : 'warn');
        } catch (err) { ctx.toast(err.message, 'err'); }
        finally { reload.disabled = false; store.refreshModules(); }
      } }, 'Reload');
      const remove = h('button.small.danger', { onclick: async e => {
        e.stopPropagation();
        if (!remove.dataset.armed) {
          remove.dataset.armed = '1'; remove.textContent = 'Click to remove';
          setTimeout(() => { if (remove.isConnected) { delete remove.dataset.armed; remove.textContent = 'Remove'; } }, 3000);
          return;
        }
        remove.disabled = true;
        try {
          const r = await conn.request('modules.uninstall', { id: rec.id }, { timeout: 60000 });
          tools.note(r.ok ? 'info' : 'err', r.ok ? `Removed ${rec.info.name || rec.id}. Its folder is in ${r.trash} (settings kept).` : `Not removed: ${r.error}`);
        } catch (err) { ctx.toast(err.message, 'err'); }
        finally { remove.disabled = false; store.refreshModules(); }
      } }, 'Remove');
      rec.where = h('span.dim.modpath');
      rec.actions.append(reload, remove, rec.where);
    }

    function sectionCtx(rec) {
      const settingsPath = `modules.${rec.id}`;
      return {
        conn, store, toast: ctx.toast, ctx,
        get module() { return rec.info; },
        settingsPath,
        /** bindSetting on settings.modules.<id>.<key> */
        bind: (el, key, opts) => bindSetting(store, el, `${settingsPath}.${key}`, opts),
        /** a schema-driven control for one field */
        field: key => {
          const s = rec.info.settings_schema || {};
          return control(sectionCtx(rec), key, (s.properties || {})[key] || {});
        },
        form: keys => schemaForm(sectionCtx(rec), keys) || h('span'),
        lamp: st => h(`span.${lampClass(st).replace(/ /g, '.')}`),
        isRunning: () => !!rec.info.running,
        request: (cmd, data, opts) => conn.request(cmd, data || {}, opts),
        onStatus: fn => { rec.statusFns.add(fn); fn(rec.info.status || {}, rec.info); return () => rec.statusFns.delete(fn); },
        onInfo: fn => { rec.infoFns.add(fn); fn(rec.info); return () => rec.infoFns.delete(fn); },
        onShow: fn => { rec.showFns.add(fn); return () => rec.showFns.delete(fn); },
      };
    }

    function update(m) {
      const rec = sections.get(m.id);
      if (!rec) return;
      const prevStatus = JSON.stringify(rec.info.status), prevRun = rec.info.running;
      rec.info = { ...rec.info, ...m };
      const st = rec.info.status || {};
      rec.lamp.className = lampClass(st);
      rec.stat.textContent = st.text || (rec.info.running ? 'Running' : rec.info.enabled ? 'Not running' : 'Off');
      rec.stat.title = st.detail || '';
      rec.lamp.title = st.detail || st.text || '';
      if (document.activeElement !== rec.en) rec.en.checked = !!rec.info.enabled;
      rec.en.disabled = !!rec.info.broken;
      rec.el.classList.toggle('off', !rec.info.enabled);
      const user = !!rec.info.user;
      clear(rec.kind).append(user
        ? h('span.badge.user', h('b', 'user'), h('i', rec.info.created_by === 'coding_agent' ? 'by agent' : 'module'))
        : h('span.badge.builtin', h('b', 'built'), h('i', 'in')));
      rec.kind.title = user ? (rec.info.created_by === 'coding_agent' ? 'A user module made by the coding agent' : 'A user module')
        : 'Built into Connor (can be turned off, not removed)';
      if (rec.info.version) rec.ver.textContent = `v${rec.info.version}`;
      rec.actions.classList.toggle('hidden', !user);
      if (user && rec.where) rec.where.textContent = [rec.info.author && `by ${rec.info.author}`, rec.info.path].filter(Boolean).join(' · ');
      rec.desc.textContent = rec.info.description || '';
      const probs = [...(rec.info.missing || [])];
      if (rec.info.error && rec.info.enabled && !rec.info.running) probs.push(`Failed to start: ${rec.info.error}`);
      rec.problems.textContent = probs.join(' ');
      rec.problems.classList.toggle('hidden', !probs.length || (!rec.info.enabled && !rec.info.broken));
      clear(rec.keys);
      const secrets = rec.info.secrets || [];
      rec.keys.classList.toggle('hidden', !secrets.length);
      if (secrets.length) {
        rec.keys.append(h('span.dim', 'Keys:'), ...secrets.map(s => h('span.row',
          h(`span.lamp${s.set ? '.on' : ''}`), h('span', s.label || s.name))),
          h('button.small', { onclick: e => { e.stopPropagation(); ctx.switchTab('keys'); } }, 'Keys tab'));
      }
      const tools = rec.info.tools || [];
      rec.foot.textContent = tools.length ? `Tools: ${tools.join(', ')}` : '';
      if (JSON.stringify(rec.info.status) !== prevStatus || rec.info.running !== prevRun) {
        rec.statusFns.forEach(fn => { try { fn(st, rec.info); } catch (e) { console.error(e); } });
      }
      rec.infoFns.forEach(fn => { try { fn(rec.info); } catch (e) { console.error(e); } });
    }

    function render(mods) {
      empty.classList.toggle('hidden', !!(mods && mods.length));
      if (!mods) return;
      const ids = mods.map(m => m.id);
      for (const [id, rec] of sections) if (!ids.includes(id)) { rec.el.remove(); sections.delete(id); }
      for (const m of mods) {
        if (!sections.has(m.id)) {
          const rec = makeSection(m);
          sections.set(m.id, rec);
          list.append(rec.el);
          applyOpen(rec);
        }
        update(m);
      }
      // keep the core's order
      const want = ids.map(id => sections.get(id).el);
      if ([...list.children].some((c, i) => c !== want[i])) list.append(...want);
      if (!mods.length) { empty.textContent = 'No modules installed.'; empty.classList.remove('hidden'); }
    }

    store.watch('modules', render);
    // a user module's ui.js arrived (or was reloaded / removed): rebuild its open section
    window.addEventListener('connor:module-defined', e => {
      const rec = sections.get(e.detail && e.detail.id);
      if (rec && rec.built) { rec.statusFns.clear(); rec.infoFns.clear(); rec.showFns.clear(); build(rec); if (open[rec.id]) rec.showFns.forEach(fn => fn()); }
    });
    this._onShow = () => {
      store.refreshModules();
      for (const rec of sections.values()) if (open[rec.id]) rec.showFns.forEach(fn => { try { fn(); } catch (e) { console.error(e); } });
    };
  },

  show() { if (this._onShow) this._onShow(); },
};

// ------------------------------------------------------------------ toolbar
const isAbs = p => /^([A-Za-z]:[\\/]|\\\\)/.test(p);

/** PASS / FAIL text of a check report (modules.validate / install). */
export function reportText(r) {
  if (!r) return '';
  const lines = [`${r.ok ? 'PASS' : 'FAIL'}: ${r.name || '?'} (${r.id || '?'}) ${r.version || ''}`.trim()];
  for (const x of r.errors || []) lines.push(`  error: ${x}`);
  for (const x of r.warnings || []) lines.push(`  warning: ${x}`);
  for (const x of r.notes || []) lines.push(`  note: ${x}`);
  if (r.tools && r.tools.length) lines.push(`  tools: ${r.tools.join(', ')}`);
  if (r.tests && r.tests.ran) lines.push(`  tests: ${r.tests.summary}`);
  return lines.join('\n');
}

function toolbar(ctx) {
  const { conn, bridge } = ctx;
  const note = h('pre.note.modnote.hidden');
  const setNote = (level, text) => {
    note.className = 'note modnote' + (level === 'err' ? ' err' : level === 'warn' ? ' warn' : '');
    note.textContent = text;
    note.classList.toggle('hidden', !text);
  };
  // ---- install
  const path = h('input', { type: 'text', spellcheck: false, style: { flex: '1', minWidth: '260px' },
    title: 'A module folder (with module.json) or a .zip of one' });
  const pick = dir => async () => {
    if (!bridge || !bridge.openFile) return;
    const p = await bridge.openFile(dir ? [] : [{ name: 'Module package', extensions: ['zip'] }],
      { directory: dir, title: dir ? 'Choose a module folder' : 'Choose a module .zip' });
    if (p) path.value = p;
  };
  const busy = on => [checkBtn, installBtn].forEach(b => { b.disabled = on; });
  const checkBtn = h('button.small', { onclick: async () => {
    const p = path.value.trim();
    if (!isAbs(p)) { setNote('warn', 'Choose a module folder or .zip first.'); return; }
    if (!checkBtn.dataset.armed) {                   // the full check runs the module's code: say so first
      checkBtn.dataset.armed = '1'; checkBtn.textContent = 'Click again to run it';
      setNote('warn', 'The full check loads and runs the module’s code (in a separate process, so it can’t crash Connor, '
        + 'but with your permissions). Only check modules you trust. Install shows you what the module is before anything runs.');
      setTimeout(() => { if (checkBtn.isConnected) { delete checkBtn.dataset.armed; checkBtn.textContent = 'Check'; } }, 6000);
      return;
    }
    delete checkBtn.dataset.armed; checkBtn.textContent = 'Check';
    busy(true); setNote('info', 'Checking…');
    try { const r = await conn.request('modules.validate', { path: p }, { timeout: 600000 }); setNote(r.ok ? 'info' : 'err', reportText(r)); }
    catch (e) { setNote('err', e.message); } finally { busy(false); }
  }, title: 'Runs the module’s code in a separate process and its tests' }, 'Check');
  const installBtn = h('button', { onclick: async () => {
    const p = path.value.trim();
    if (!isAbs(p)) { setNote('warn', 'Choose a module folder or .zip first.'); return; }
    busy(true); setNote('info', 'Checking the module - then Connor asks you to confirm…');
    try {
      const r = await conn.request('modules.install', { path: p }, { timeout: 1200000 });
      if (r.ok) { setNote('info', `Installed ${r.module && r.module.name} (${r.id}) and turned it on.\n${reportText(r.report)}`); path.value = ''; }
      else setNote(r.declined ? 'warn' : 'err', `Not installed: ${r.error}${r.report ? `\n${reportText(r.report)}` : ''}`);
    } catch (e) { setNote('err', e.message); } finally { busy(false); ctx.store.refreshModules(); }
  } }, 'Install');
  const installBox = h('fieldset.hidden', h('legend', 'Install a module'),
    h('div.row.wrap', h('label', 'Folder or .zip:'), path,
      bridge && bridge.openFile ? h('button.small', { onclick: pick(true) }, 'Folder…') : null,
      bridge && bridge.openFile ? h('button.small', { onclick: pick(false) }, '.zip…') : null, checkBtn, installBtn),
    h('div.hint', 'Connor checks the module first, then shows what it is, the keys and Python packages it needs, and asks you. ',
      'A module runs with the same permissions as Connor - install only modules you trust.'));
  // ---- create with the coding agent
  const what = h('textarea', { rows: 3, title: 'Describe the feature: what it does, when Connor should use it, any settings' });
  const mid = h('input', { type: 'text', spellcheck: false, style: { width: '150px' }, title: 'Optional module id (a-z, 0-9, _)' });
  const why = h('span.dim');
  const createBtn = h('button', { onclick: async () => {
    const description = what.value.trim();
    if (!description) { setNote('warn', 'Describe what the module should do.'); return; }
    createBtn.disabled = true;
    try {
      const r = await conn.request('modules.create', { description, id: mid.value.trim() }, { timeout: 200000 });
      if (r.ok) { setNote('info', `${r.message}\nWorkspace: ${r.folder}`); what.value = ''; mid.value = ''; }
      else setNote(r.declined ? 'warn' : 'err', `Not started: ${r.error}`);
    } catch (e) { setNote('err', e.message); } finally { createBtn.disabled = false; refreshReady(); }
  } }, 'Start');
  const createBox = h('fieldset.hidden', h('legend', 'Create a module with the coding agent'),
    h('div.form', h('label', 'What it does:'), what, h('label', 'Id:'), h('div.row', mid, h('span.dim', 'optional'), h('span.grow'), why, createBtn)),
    h('div.hint', 'The coding agent writes it in the module workspace (Connor\\modules-dev) following its AGENTS.md and the check script. ',
      'When it is done, Connor checks it again and asks you before installing it.'));
  async function refreshReady() {
    try {
      const w = await conn.request('modules.workspace', {}, { timeout: 8000 });
      const ok = w.ready && w.ready.ok;
      createBtn.disabled = !ok;
      why.textContent = ok ? '' : (w.ready && w.ready.why) || '';
    } catch { createBtn.disabled = true; why.textContent = 'Core not connected.'; }
  }
  const toggle = (box, other) => () => { other.classList.add('hidden'); box.classList.toggle('hidden'); if (box === createBox) refreshReady(); };
  const openBtn = bridge && bridge.openFolder ? h('button.small', { onclick: () => bridge.openFolder('modules') }, 'Open modules folder') : null;
  const rescan = h('button.small', { title: 'Load module folders copied into Connor\\modules by hand', onclick: async () => {
    try {
      const r = await conn.request('modules.rescan', {}, { timeout: 60000 });
      const errs = Object.entries(r.errors || {});
      setNote(errs.length ? 'warn' : 'info', (r.new.length ? `Found: ${r.new.join(', ')} (off until you enable them).` : 'No new modules.')
        + (errs.length ? `\n${errs.map(([k, v]) => `  ${k}: ${v.error}`).join('\n')}` : ''));
    } catch (e) { setNote('err', e.message); }
  } }, 'Rescan');
  const bar = h('div.row.wrap.modtoolbar',
    h('button', { onclick: toggle(installBox, createBox) }, 'Install module…'),
    h('button', { onclick: toggle(createBox, installBox) }, 'Create with coding agent…'),
    h('span.grow'), rescan, openBtn);
  conn.on('modules.install', d => {
    if (d && (d.stage === 'progress' || d.stage === 'installing') && d.line) setNote('info', `${note.textContent}\n${d.line}`.trim().split('\n').slice(-12).join('\n'));
  });
  return { el: h('div.modtools', bar, installBox, createBox, note), note: setNote };
}
