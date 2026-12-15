// Overlay tab: cards drop down from the top of the desktop. The core decides what shows and stays
// quiet while the owner is in VR (connor/overlay.py); these are its settings, a preview in the tab,
// and Test, which shows a sample card on the real screen.
import { h, clear } from '../dom.js';
import { bindSetting, bindRadios } from '../store.js';
import { renderCard } from '../cards.js';
import { isUnavailable } from '../ws.js';

const POSITIONS = [['top_left', 'Top left'], ['top_center', 'Top centre'], ['top_right', 'Top right']];
const SAMPLE = { kind: 'text', data: { title: 'Overlay test', body: 'Cards drop down here, then slide back up. Nothing here takes a click.' } };
const SAMPLE_CAPTION = 'What Connor heard shows here.';
const SAMPLE_REPLY = 'Its reply shows under that, and stays while it speaks.';
const PREVIEW_ZOOM = 0.72;      // the strip below is smaller than the screen

export default {
  id: 'overlay',
  label: 'Overlay',

  mount(page, ctx) {
    const { conn, store, bridge } = ctx;
    page.classList.add('page-scroll');

    // ---------------------------------------------------------- live preview
    let testTimer = null;
    let dragging = false;
    const testOnScreen = async quiet => {
      try {
        await conn.request('overlay.test');
        note.classList.add('hidden');
      } catch (e) {
        if (quiet) return;
        note.textContent = isUnavailable(e) ? 'Core not connected.' : e.message;
        note.classList.remove('hidden');
      }
    };
    const previewSoon = () => {
      clearTimeout(testTimer);
      testTimer = setTimeout(() => testOnScreen(true), 350);
    };
    const changed = () => { renderPreview(); if (page.classList.contains('active') && store.settings) previewSoon(); };

    function slider(path, min, max, step, fmt, dflt, scale = 1) {
      const el = h('input', { type: 'range', min, max, step });
      const val = h('span.val', { style: { width: '64px' } });
      const read = () => (store.get(path) ?? dflt) * scale;
      store.watch('settings', () => {
        if (!dragging) el.value = read();
        val.textContent = fmt(+el.value);
        el.disabled = false;
      });
      if (!store.settings) el.disabled = true;
      el.addEventListener('input', () => { dragging = true; val.textContent = fmt(+el.value); renderPreview(+el.value / scale, path); });
      el.addEventListener('change', async () => {
        dragging = false;
        await store.patch(path, +el.value / scale).catch(() => {});
        changed();
      });
      return h('div.slider-row', el, val);
    }

    // ---------------------------------------------------------- settings
    const enabled = h('input', { type: 'checkbox' });
    bindSetting(store, enabled, 'overlay.enabled');
    const positions = POSITIONS.map(([v]) => h('input', { type: 'radio', name: 'overlay-pos', value: v }));
    bindRadios(store, positions, 'overlay.position');
    positions.forEach(r => r.addEventListener('change', () => setTimeout(changed, 0)));
    const monitor = h('select');
    const statusLamp = h('span.lamp');
    const statusText = h('span', '-');

    const box = h('fieldset', h('legend', 'Desktop overlay'),
      h('div.form',
        h('label', 'Overlay:'), h('label.check', enabled, 'Show answer cards at the top of my desktop'),
        h('label', 'Now:'), h('span.row', statusLamp, statusText),
        h('label', 'Position:'), h('div.row', POSITIONS.map(([, label], i) => h('label.check', positions[i], label))),
        h('label', 'Monitor:'), monitor,
        h('label', 'Size:'), slider('overlay.scale', 60, 200, 5, v => `${Math.round(v)}%`, 1, 100),
        h('label', 'Visible for:'), slider('vr.popup_seconds', 2, 60, 1, v => `${Math.round(v)} s`, 8)),      // the one card time: the VR tab has it too
      h('div.hint', { style: { marginTop: '8px' } },
        'The overlay never takes a click or the keyboard: everything under it keeps working. While you are in VR it stays ',
        'quiet and cards pop up in the headset as usual; SteamVR running with the headset off still counts as the desktop. ',
        'Connor stays on top of normal windows and borderless games. ',
        'Games in exclusive fullscreen cannot be drawn over: set them to borderless to see cards there.'));

    // ---------------------------------------------------------- transcription
    const caption = h('select', [['off', 'Off'], ['said', 'What I said'], ['said_reply', 'What I said and the reply']]
      .map(([v, l]) => h('option', { value: v }, l)));
    bindSetting(store, caption, 'overlay.caption');
    caption.addEventListener('change', () => setTimeout(changed, 0));
    const capBox = h('fieldset', h('legend', 'Transcription'),
      h('div.form',
        h('label', 'Caption:'), h('div.row', caption, h('span.dim', 'on the desktop, and in the headset while you are in VR'))),
      h('div.hint', { style: { marginTop: '8px' } },
        'A small caption while you talk to Connor, in the headset while you are in VR and on the desktop otherwise, ',
        'the same rule as cards. It stays under a card, never over it, and works with the card overlay off, using the ',
        'position, monitor and size set here (opacity is in the Advanced tab). Connor never reads it aloud. With voice activation nothing shows ',
        'before the wake word, and speech you send to the VRChat chatbox never shows.'),
      h('div.hint', { style: { marginTop: '8px' } },
        'The reply shows when Connor answers something you said, or speaks a result by itself. A long reply is shown in ',
        'pages, turning as Connor speaks (by reading speed when there is no speech). It stays while Connor speaks and goes a moment ',
        'after. Talking again clears it, and what you type never shows here.'));

    // ---------------------------------------------------------- kinds
    const kindsBody = h('div.ovl-kinds');
    const kindsBox = h('fieldset', h('legend', 'Which cards show'), kindsBody,
      h('div.hint', { style: { marginTop: '8px' } }, 'The same cards that pop up in VR. Long notes and long lists stay in the chat.'));
    let kinds = [];
    function renderKinds() {
      clear(kindsBody);
      const hidden = store.get('overlay.hidden_kinds') || [];
      for (const k of kinds) {
        const c = h('input', { type: 'checkbox', checked: !hidden.includes(k.kind) });
        c.addEventListener('change', () => {
          const now = new Set(store.get('overlay.hidden_kinds') || []);
          if (c.checked) now.delete(k.kind); else now.add(k.kind);
          store.patch('overlay.hidden_kinds', [...now]).catch(() => {});
        });
        kindsBody.append(h('label.check', c, k.label));
      }
    }
    async function loadKinds() {
      try { kinds = (await conn.request('overlay.kinds')).kinds || []; renderKinds(); }
      catch (e) { clear(kindsBody).append(h('span.unavailable', isUnavailable(e) ? 'Core not connected.' : e.message)); }
    }

    // ---------------------------------------------------------- preview
    const strip = h('div.ovl-strip');
    const note = h('div.note.warn.hidden', { style: { marginTop: '8px' } });
    const previewBox = h('fieldset', h('legend', 'Preview'), strip, note,
      h('div.row', { style: { marginTop: '8px' } },
        h('button', { title: 'Show a sample card on your screen now', onclick: () => testOnScreen(false) }, 'Test'),
        h('span.dim', 'Shows a sample card on the screen. Changes here also show one.')));
    /** Draw the preview; `value` is a slider position not saved yet. */
    function renderPreview(value, path) {
      const s = { ...(store.get('overlay') || {}) };
      if (path === 'overlay.scale') s.scale = value;
      const island = h('div.island');
      island.style.setProperty('--s', String((s.scale || 1) * PREVIEW_ZOOM));
      island.style.opacity = String(s.opacity || 1);
      island.append(renderCard(SAMPLE, { compact: true }));
      const stack = h('div.ovl-stack', island);
      const under = el => {
        el.style.setProperty('--s', String((s.scale || 1) * PREVIEW_ZOOM));
        el.style.opacity = String(s.opacity || 1);
        stack.append(el);
      };
      if (s.caption !== 'off') under(h('div.capline.final', h('div.t', h('span', SAMPLE_CAPTION))));
      if (s.caption !== 'off' && s.caption !== 'said') under(h('div.capline.capreply', h('div.t', SAMPLE_REPLY)));
      strip.dataset.pos = s.position || 'top_center';
      clear(strip).append(stack);
    }
    store.watch('settings', () => renderPreview());
    store.watch('settings', () => { if (kinds.length) renderKinds(); });

    // ---------------------------------------------------------- monitors
    async function loadDisplays() {
      clear(monitor);
      monitor.append(h('option', { value: '' }, 'Primary monitor'));
      const list = bridge && bridge.overlay ? await bridge.overlay.displays().catch(() => []) : [];
      for (const d of list) monitor.append(h('option', { value: d.id }, `${d.label}${d.primary ? ' - primary' : ''}`));
      monitor.value = String(store.get('overlay.monitor') || '');
    }
    bindSetting(store, monitor, 'overlay.monitor', { label: () => 'Monitor not connected (uses the primary)' });
    monitor.addEventListener('change', () => setTimeout(changed, 0));

    // ---------------------------------------------------------- status
    function renderStatus(st) {
      const on = st && st.enabled;
      statusLamp.className = 'lamp' + (st && st.vr_active ? ' warn' : on ? ' on' : '');
      statusText.textContent = !st ? '-' : st.vr_active ? 'Quiet: you are in VR' : on ? 'Waiting for cards' : 'Off';
    }
    const loadStatus = () => conn.request('overlay.status').then(renderStatus).catch(() => renderStatus(null));
    store.watch('state', () => { if (page.classList.contains('active')) loadStatus(); });
    store.watch('settings', () => { if (page.classList.contains('active')) loadStatus(); });

    page.append(h('div.cols', h('div', box, capBox), h('div', previewBox, kindsBox)));

    this._onShow = () => { loadDisplays(); loadKinds(); loadStatus(); };
    conn.on('hello', () => { if (page.classList.contains('active')) this._onShow(); });
  },

  show() { if (this._onShow) this._onShow(); },
};
