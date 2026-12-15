// The Bindings section of the Advanced tab: global hotkeys (with recorder) and the SteamVR controller
// help. How the Talk key behaves stays in the Voice tab, in plain view: this is only which keys.
// A module adds a row with defineModule({hotkeys: [{key, label, needs?, needsText?}]}): `key` is its
// setting, `needs` a setting that has to be on for the key to do anything.
import { h, prettyCombo } from './dom.js';
import { isUnavailable } from './ws.js';
import { moduleDefs } from './modules/index.js';

const ACTIONS = [
  ['talk', 'Talk', 'ctrl+shift+space'],
  ['stop_speaking', 'Stop speaking / cancel', 'ctrl+shift+backspace'],
  ['desktop_capture', 'Capture desktop & ask', 'ctrl+shift+f12'],
];
const KEY_WORDS = 'bindings shortcut shortcuts keyboard hotkey hotkeys keys record';
const VR_WORDS = 'bindings steamvr vr headset controller controllers buttons binding editor open bindings actions';

/** -> {box, head, name, matched, override, filter(query, running), show()}. filter hides what Find doesn't
 *  match, and says if anything is left. A module's row shows while running(id) says the module is on. */
export function bindingsBox(ctx) {
  const { conn, store } = ctx;
  let recording = null;                 // {path, kbd, rec, timer}
  const rows = [];                      // {el, words, module}
  const tbody = h('tbody');

  function addRow({ path, label, def = null, module = null, words = '', needs = null, needsText = '' }) {
    const kbd = h('span.kbd', '–');
    const rec = h('button.small', { onclick: () => startRecord(row) }, 'Record…');
    const reset = def === null ? null : h('button.small', { onclick: () => store.patch(path, def).catch(() => {}) }, 'Default');
    const clr = h('button.small', { onclick: () => store.patch(path, '').catch(() => {}) }, 'Clear');
    const why = needs ? h('div.hint.hidden', needsText) : null;
    const el = h('tr', { dataset: { path } }, h('td', label, why), h('td', kbd), h('td.actions', rec, ' ', reset, reset && ' ', clr));
    const row = { path, label, def, kbd, rec, el, needs, why, module, words: `${KEY_WORDS} ${label} ${words}`.toLowerCase() };
    rows.push(row);
    tbody.append(el);
  }
  for (const [key, label, def] of ACTIONS) addRow({ path: `hotkeys.${key}`, label, def });
  for (const d of moduleDefs()) {
    for (const k of d.hotkeys || []) {
      addRow({ ...k, path: `modules.${d.id}.${k.key}`, module: d.id, words: `${d.id} ${k.words || ''}`,
        needs: k.needs ? `modules.${d.id}.${k.needs}` : null });
    }
  }
  store.watch('settings', () => {
    for (const r of rows) {
      if (!recording || recording.path !== r.path) r.kbd.textContent = prettyCombo(store.get(r.path));
      if (r.why) r.why.classList.toggle('hidden', !!store.get(r.needs));
    }
  });

  async function startRecord(row) {
    if (recording) await stopRecord(true);
    try {
      await conn.request('hotkey.record.start');
    } catch (e) {
      ctx.toast(isUnavailable(e) ? 'Hotkey recording is unavailable (core not connected or hotkey service not running).' : e.message, 'warn');
      return;
    }
    row.kbd.textContent = 'Press a key combination…';
    row.kbd.classList.add('recording');
    row.rec.textContent = 'Cancel';
    row.rec.onclick = () => stopRecord(true);
    recording = { ...row, timer: setTimeout(() => stopRecord(true), 15000), row };
  }

  async function stopRecord(cancel) {
    if (!recording) return;
    const { row, timer } = recording;
    recording = null;
    clearTimeout(timer);
    row.kbd.classList.remove('recording');
    row.rec.textContent = 'Record…';
    row.rec.onclick = () => startRecord(row);
    row.kbd.textContent = prettyCombo(store.get(row.path));
    if (cancel) conn.request('hotkey.record.cancel').catch(() => {});
  }

  conn.on('hotkey.recorded', d => {
    if (!recording || !d.combo) return;
    const { path } = recording;
    stopRecord(false);
    store.patch(path, d.combo).catch(() => {});
  });

  const keysPart = h('div',
    h('div.bindhead', 'Keyboard shortcuts (global)'),
    h('div.gridwrap', h('table.grid', h('thead', h('tr', h('th', 'Action'), h('th', 'Keys'), h('th', ''))), tbody)),
    h('div.hint', { style: { marginTop: '6px' } }, 'Shortcuts work while any app is focused, including games. Click Record, then press the combination.'),
    h('div.row', { style: { marginTop: '6px' } },
      h('span', 'How the Talk key behaves is set in the Voice tab.'),
      h('button.small', { onclick: () => ctx.switchTab('voice') }, 'Listening mode…')));

  const openEditor = async desktop => {
    try {
      await conn.request('vr.open_bindings', { desktop });
      if (desktop) ctx.toast('Opening the binding editor on the desktop...', 'info');
    } catch (e) {
      ctx.toast(isUnavailable(e) ? 'The binding editor needs SteamVR running.' : e.message, 'warn');
    }
  };
  const vrPart = h('div', { style: { marginTop: '10px' } },
    h('div.bindhead', 'VR controllers'),
    h('p', { style: { margin: 0 } }, 'Controller buttons are bound through SteamVR’s own binding editor, so they work with any headset and controller:'),
    h('ol.steps',
      h('li', 'Put on the headset with SteamVR and Connor running.'),
      h('li', 'Open ', h('span.path', 'SteamVR → Settings → Controllers → Manage Controller Bindings'), ', or use Open bindings below.'),
      h('li', 'Pick ', h('b', 'Connor'), ' in the application list and choose ', h('b', 'Edit'), ' (or start from the default binding).'),
      h('li', 'Assign the actions: ', h('i', 'Talk to Connor'), ', ', h('i', 'Show / hide Connor panel'), ', ', h('i', 'Show camera viewfinder'), ', ', h('i', 'Grab / move panel'), ', and if you use the VRChat module, ', h('i', 'Speak to VRChat chatbox (not Connor)'), ', which has no button until you give it one.')),
    h('div.row.wrap', { style: { marginTop: '6px' } },
      h('button.small', { title: "Opens SteamVR's controller binding editor for Connor on your desktop", onclick: () => openEditor(true) }, 'Open bindings'),
      h('button.small', { title: "Opens SteamVR's controller binding editor for Connor inside the headset", onclick: () => openEditor(false) }, 'Open bindings in VR')),
    h('div.hint', { style: { marginTop: '6px' } }, 'Bindings are saved per controller type by SteamVR, not by Connor.'));

  // A section like every group of the Advanced tab (tabs/advanced.js groupBox): a details whose summary is the
  // chevron, the title, the number of shortcut rows shown, and a marker while a key is not its default. The tab
  // owns whether it is open (the same remembered choice, Find and Expand all as the groups): it reads
  // name / matched / override here and handles the click on `head`.
  const count = h('span.advcount');
  const mark = h('span.advmark.hidden', 'changed');
  const head = h('summary', { title: 'Show or hide these settings' }, h('span.advchev'), h('span.advtitle', 'Bindings'), count, mark);
  const box = h('details.advsec', { dataset: { sec: 'bindings', group: 'Bindings' } }, head, h('div.advbody', keysPart, vrPart));
  const rec = { box, head, name: 'Bindings', matched: 0, override: null };

  let live = () => true;                 // is this module on (set by filter)
  /** The marker: a shown row with a default whose key is not it. Before the settings arrive nothing is marked. */
  function paintMark() {
    const names = rows.filter(r => r.def != null && (!r.module || live(r.module)) && store.get(r.path) != null
      && String(store.get(r.path)).toLowerCase() !== r.def).map(r => r.label);
    mark.classList.toggle('hidden', !names.length);
    mark.title = names.length ? `Not at the default: ${names.join(', ')}` : '';
    box.dataset.changed = names.length ? String(names.length) : '';
  }
  store.watch('settings', paintMark);

  return Object.assign(rec, {
    /** Hide what Find doesn't match; -> whether anything is left. Sets the count and the marker too. */
    filter(q, running) {
      live = running;
      let keys = 0, all = 0;
      for (const r of rows) {
        const here = !r.module || running(r.module);
        const on = here && (!q || r.words.includes(q));
        r.el.classList.toggle('hidden', !on);
        if (here) all += 1;
        if (on) keys += 1;
      }
      const vr = !q || VR_WORDS.includes(q);
      keysPart.classList.toggle('hidden', !keys);
      vrPart.classList.toggle('hidden', !vr);
      vrPart.style.marginTop = keys ? '10px' : '0';
      box.classList.toggle('hidden', !keys && !vr);
      rec.matched = keys + (vr ? 1 : 0);
      count.textContent = ` · ${q && keys !== all ? `${keys} of ${all}` : all}`;
      paintMark();
      return keys > 0 || vr;
    },
    show() { box.scrollIntoView({ block: 'start' }); },
  });
}
