// Advanced tab: the tuning knobs, like the Advanced page of an old property sheet, plus core
// diagnostics. Nothing here is listed by hand: any field marked {"advanced": true, "group": "..."}
// in a settings model shows up, core (settings.get's schema) or module (its settings_schema), so a
// user module needs no code. The same marker keeps the field out of the module's generic form.
// A module's rows show while it is enabled. Safety, permission and privacy settings are never here.
// Bindings (keyboard shortcuts, SteamVR's binding help) is a section of its own: bindings.js.
import { h, clear } from '../dom.js';
import { isUnavailable } from '../ws.js';
import { control, labelOf, resolve } from '../modules/form.js';
import { bindingsBox } from '../bindings.js';
import { voicesRows } from '../voices_advanced.js';
import { savePatch } from '../model_picker.js';

const same = (a, b) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);

// Which sections are open is remembered per group name, here in localStorage like the Modules tab does
// for its sections: a view choice of this window, not a setting of the core. Everything starts closed.
const LS_OPEN = 'connor.advanced.open';
const loadOpen = () => { try { return JSON.parse(localStorage.getItem(LS_OPEN) || '{}') || {}; } catch { return {}; } };
const saveOpen = o => { try { localStorage.setItem(LS_OPEN, JSON.stringify(o)); } catch { /* ignore */ } };

/** Core schema -> [[section, fields, schema]], in Settings order. */
function coreSections(schema) {
  return Object.entries(schema.properties || {}).map(([section, prop]) => {
    const ref = prop.$ref || ((prop.allOf || []).find(x => x.$ref) || {}).$ref;
    const def = ref && (schema.$defs || {})[ref.split('/').pop()];
    return [section, (def && def.properties) || {}, schema];
  });
}

export default {
  id: 'advanced',
  label: 'Advanced',

  mount(page, ctx) {
    const { conn, store } = ctx;
    page.classList.add('page-scroll');
    const rows = new Map();           // settings path -> {el, group, module, words}
    const boxes = new Map();          // group -> {box, form}
    const built = new Map();          // what was built: 'core' or a module id -> its schema's JSON
    let nextCoreRank = 0;

    let open = null;                  // group -> true when its section is open (the remembered choice), read on first use
    const remembered = () => (open || (open = loadOpen()));

    const find = h('input', { type: 'search', spellcheck: false, style: { width: '200px' } });
    const expandAll = h('button.small', { title: 'Open every section', onclick: () => setAll(true) }, 'Expand all');
    const collapseAll = h('button.small', { title: 'Close every section', onclick: () => setAll(false) }, 'Collapse all');
    const groupsHost = h('div.advcols');
    const offNote = h('div.hint.hidden', { style: { marginBottom: '10px' } });
    const noMatch = h('div.dim.hidden', 'Nothing matches.');
    const coreNote = h('div.unavailable.hidden');
    const bindings = bindingsBox(ctx);
    const voices = voicesRows(ctx);   // Send per voice, and the counts per place: rows of the Voices group
    let voicesAdded = false;
    let goToBindings = false;         // asked for before the groups above it were built
    // every section with a choice of open or closed: the groups, and Bindings (bindings.js draws it the same way)
    const sections = () => [...boxes.values(), bindings];
    find.addEventListener('input', () => { for (const b of sections()) b.override = null; sync(); });
    // not the browser's own toggle, for the same reason as the groups' (see groupBox)
    bindings.head.addEventListener('click', e => { e.preventDefault(); toggle(bindings); });

    /** One collapsible section per group: a native details whose summary is the chevron, the title, the number
     *  of settings in it, and a marker while one of them is not at its default. */
    function groupBox(name, rank) {
      if (!boxes.has(name)) {
        const form = h('div.form');
        const count = h('span.advcount');
        const mark = h('span.advmark.hidden', 'changed');
        const head = h('summary', { title: 'Show or hide these settings' }, h('span.advchev'), h('span.advtitle', name), count, mark);
        const box = h('details.advsec', { dataset: { group: name } }, head, form);
        const rec = { box, form, rank, name, count, mark, matched: 0, override: null };
        // not the browser's own toggle: while Find opens the matching sections by itself, a click has to know which state it sees
        head.addEventListener('click', e => { e.preventDefault(); toggle(rec); });
        boxes.set(name, rec);
        groupsHost.append(box);
      }
      return boxes.get(name);
    }

    const query = () => find.value.trim().toLowerCase();
    /** Open when asked to (a click while Find is on, or Expand all), else when Find matches in it, else as remembered. */
    const wantOpen = rec => (rec.override !== null ? rec.override : (!!query() && rec.matched > 0) || !!remembered()[rec.name]);
    function toggle(rec) {
      if (query()) rec.override = !rec.box.open;          // while Find is on, a click only changes this search
      else { remembered()[rec.name] = !rec.box.open; saveOpen(open); }
      rec.box.open = wantOpen(rec);
    }
    function setAll(on) {
      for (const rec of sections()) { remembered()[rec.name] = on; rec.override = query() ? on : null; }
      saveOpen(open);
      for (const rec of sections()) rec.box.open = wantOpen(rec);
    }
    /** Open Bindings (and keep it open, as a person asked to go there), then bring it into view. */
    function showBindings() {
      remembered()[bindings.name] = true;
      saveOpen(open);
      bindings.override = null;
      bindings.box.open = true;
      bindings.show();
    }

    /** Core groups first, then the modules in the core's order, whichever arrived first. */
    function arrange() {
      const order = [...boxes.values()].sort((a, b) => a.rank - b.rank).map(b => b.box);
      if (order.some((b, i) => groupsHost.children[i] !== b)) groupsHost.append(...order);
    }

    function addRow(mctx, key, raw, schema, fallbackGroup, moduleId, rank) {
      const p = { ...resolve(schema, raw), ...raw, anyOf: undefined };
      const path = `${mctx.settingsPath}.${key}`;
      if (rows.has(path)) return;
      const label = labelOf(key, p);
      // a model (its setting names the provider's as provider_key) goes back as the pair: an empty provider with it
      const pair = p.provider_key ? { providerPath: `${mctx.settingsPath}.${p.provider_key}`, modelPath: path } : null;
      const reset = h('button.small', { title: pair ? 'Back to the Fast model' : `Back to ${p.default === '' ? 'empty' : p.default}`,
        onclick: () => (pair ? store.patchMany(savePatch(pair, '', p.default)) : store.patch(path, p.default)).catch(() => {}) }, 'Default');
      const atDefault = () => same(store.get(path), p.default) && (!pair || same(store.get(pair.providerPath), ''));
      store.watch('settings', () => { reset.disabled = atDefault(); });
      const group = p.group || fallbackGroup;
      const hint = p.type !== 'boolean' && p.description ? h('div.hint.full', p.description) : null;
      const el = h('div.advrow', { dataset: { path } }, h('label', label), h('div.advctl', control(mctx, key, p), reset), hint);
      groupBox(group, rank).form.append(el);
      rows.set(path, { el, group, module: moduleId, live: true, on: true,
        count: () => 1, changed: () => (atDefault() ? [] : [label.replace(/:$/, '')]),
        words: `${group} ${label} ${p.description || ''} ${key}`.toLowerCase() });
    }

    function addCore(schema) {
      const text = JSON.stringify(schema);
      if (built.get('core') === text) return;
      built.set('core', text);
      for (const [section, fields, sch] of coreSections(schema)) {
        for (const [key, raw] of Object.entries(fields)) {
          if (raw.advanced) addRow({ ...ctx, store, settingsPath: section }, key, raw, sch, section, null, nextCoreRank++);
        }
      }
      arrange();
    }

    /** The Voices group is the core's (Update a voice's short version by itself); the rows for each voice and place go in it. */
    function addVoices() {
      if (voicesAdded) return;
      voicesAdded = true;
      groupBox('Voices', nextCoreRank++).form.append(voices.el);
      rows.set('voices', { el: voices.el, group: 'Voices', module: null, live: true, on: true,
        count: voices.count, changed: voices.changedNames, words: `voices ${voices.words}` });
      arrange();
    }

    function addModules() {
      (store.modules || []).forEach((m, i) => {
        const schema = m.settings_schema;
        const text = schema ? JSON.stringify(schema.properties) : '';
        if (!text || built.get(m.id) === text) return;
        built.set(m.id, text);
        for (const [key, raw] of Object.entries(schema.properties || {})) {
          if (raw.advanced) addRow({ ...ctx, store, settingsPath: `modules.${m.id}` }, key, raw, schema, m.name || m.id, m.id, 10000 + i);
        }
      });
      arrange();
    }

    /** Each header's count and changed marker, and whether its section is open. Rows of a module that is off count for nothing. */
    function paintHeads() {
      const q = query();
      const tot = new Map(), hit = new Map(), changed = new Map();
      for (const r of rows.values()) {
        if (!r.live) continue;
        const n = r.count();
        tot.set(r.group, (tot.get(r.group) || 0) + n);
        if (r.on) hit.set(r.group, (hit.get(r.group) || 0) + n);
        const names = r.changed();
        if (names.length) changed.set(r.group, [...(changed.get(r.group) || []), ...names]);
      }
      for (const [name, rec] of boxes) {
        const all = tot.get(name) || 0, some = hit.get(name) || 0;
        rec.matched = some;
        rec.count.textContent = ` · ${q && some !== all ? `${some} of ${all}` : all}`;
        const names = changed.get(name) || [];
        rec.mark.classList.toggle('hidden', !names.length);
        rec.mark.title = names.length ? `Not at the default: ${names.join(', ')}` : '';
        rec.box.dataset.changed = names.length ? String(names.length) : '';
        rec.box.open = wantOpen(rec);
      }
      bindings.box.open = wantOpen(bindings);
    }

    function sync() {
      const q = find.value.trim().toLowerCase();
      const mods = new Map((store.modules || []).map(m => [m.id, m]));
      const shown = new Map();
      const off = new Set();
      for (const r of rows.values()) {
        const mod = r.module && mods.get(r.module);
        const live = !r.module || !!(mod && mod.enabled);
        if (!live) off.add((mod && mod.name) || r.module);
        const on = live && (!q || r.words.includes(q));
        r.el.classList.toggle('hidden', !on);
        r.live = live;
        r.on = on;
        if (on) shown.set(r.group, true);
      }
      for (const [name, b] of boxes) b.box.classList.toggle('hidden', !shown.has(name));
      paintHeads();
      const anyBinding = bindings.filter(q, id => !!(mods.get(id) && mods.get(id).enabled));
      bindings.box.open = wantOpen(bindings);       // (Find has just said whether a shortcut matches)
      noMatch.classList.toggle('hidden', !(q && !shown.size && !anyBinding));
      offNote.textContent = off.size ? `Turned off: ${[...off].sort().join(', ')}. Their settings show here while the module is on (Modules tab).` : '';
      offNote.classList.toggle('hidden', !off.size);
    }

    async function loadCore() {
      try {
        const r = await conn.request('settings.get', {}, { timeout: 8000 });
        coreNote.classList.add('hidden');
        if (r && r.schema) addCore(r.schema);
        addVoices();
        voices.load().then(paintHeads);        // (the voices arrive after the rest: the count of the Voices group)
        addModules();
        sync();
        if (goToBindings) { goToBindings = false; showBindings(); }
      } catch (e) {
        coreNote.textContent = isUnavailable(e) ? 'Core not connected.' : e.message;
        coreNote.classList.remove('hidden');
      }
    }
    store.watch('modules', () => { addModules(); sync(); });
    store.watch('settings', paintHeads);             // the changed markers follow every edit and every Default

    // ---------------------------------------------------------- diagnostics
    const svcBody = h('tbody');
    const toolsLine = h('div.hint', { style: { marginTop: '6px' } });
    const diagBox = h('fieldset', h('legend', 'Diagnostics'),
      h('div.gridwrap', { style: { maxHeight: '220px' } },
        h('table.grid', h('thead', h('tr', h('th', 'Service'), h('th', 'Status'))), svcBody)),
      toolsLine,
      h('div.row', { style: { marginTop: '8px' } },
        h('button.small', { onclick: loadStatus }, 'Refresh'),
        ctx.bridge && ctx.bridge.restartCore && h('button.small', { onclick: () => ctx.bridge.restartCore() }, ctx.bridge.attach ? 'Reconnect' : 'Restart core')));

    async function loadStatus() {
      try {
        const r = await conn.request('status.get');
        clear(svcBody);
        const errs = r.service_errors || {};
        const names = [...new Set([...(r.services || []), ...Object.keys(errs)])];
        if (!names.length) svcBody.append(h('tr', h('td', { colspan: 2, class: 'dim' }, 'No services registered yet.')));
        for (const n of names) {
          svcBody.append(h('tr', h('td', n), h('td', errs[n]
            ? h('span', { title: errs[n] }, h('span.badge.bad', h('b', 'svc'), h('i', 'error')), ' ', h('span.dim', String(errs[n]).slice(0, 120)))
            : h('span.badge', h('b', 'svc'), h('i', 'running')))));
        }
        const te = r.tool_import_errors || {};
        const teN = Array.isArray(te) ? te.length : Object.keys(te).length;
        toolsLine.textContent = `${(r.tools || []).length} tools loaded${teN ? `, ${teN} failed to import` : ''}.`;
        toolsLine.title = teN ? JSON.stringify(te, null, 1) : (r.tools || []).join(', ');
      } catch (e) {
        clear(svcBody).append(h('tr', h('td', { colspan: 2, class: 'unavailable' }, isUnavailable(e) ? 'Core not connected.' : e.message)));
      }
    }

    page.append(
      h('div.note', { style: { marginBottom: '8px' } }, 'Fine tuning and key bindings. The defaults suit almost every setup. Permissions, confirmations and privacy settings are never here.'),
      h('div.row', { style: { marginBottom: '8px' } }, h('label', 'Find:'), find, expandAll, collapseAll),
      coreNote, noMatch, groupsHost, offNote, bindings.box, diagBox);
    sync();

    this._open = () => {
      find.value = '';
      for (const b of sections()) b.override = null;
      sync();
      goToBindings = true;
      showBindings();
    };
    this._onShow = () => { loadCore(); loadStatus(); };
    conn.on('hello', () => { if (page.classList.contains('active')) this._onShow(); });
  },

  show() { if (this._onShow) this._onShow(); },

  /** switchTab('bindings'): the Bindings section. */
  open() { if (this._open) this._open(); },
};
