// VR tab: headset status, panel placement, where the subtitles and answer cards float (sliders and a preview),
// hand-frame capture, startup, recent captures. Tuning (fade level, hold time, deadzone, default prompt) is in
// the Advanced tab.
import { h, clear, fmtDateTime, safeImg } from '../dom.js';
import { bindSetting, bindRadios } from '../store.js';
import { openLightbox } from '../cards.js';
import { diskText } from '../capgone.js';
import { isUnavailable } from '../ws.js';
import { previewBoxes, heightWords } from '../vrplace.js';

// Where the subtitles (what Connor heard and its reply under it) and the answer cards float in the headset:
// [default, lowest, highest] in each setting's own unit (metres, or percent). core/connor/config.py (VR and
// VR_PLACEMENT) holds the same numbers, and a test compares them. The defaults are where they have always been.
const VR_PLACE = {
  subtitles: { caption_height_m: [0.25, -0.2, 0.6], caption_distance_m: [0.85, 0.4, 2.0], caption_size_pct: [100, 50, 200] },
  cards: { popup_height_m: [-0.18, -0.6, 0.4], popup_distance_m: [0.8, 0.4, 2.0], popup_size_pct: [100, 50, 200] },
};

export default {
  id: 'vr',
  label: 'VR',

  mount(page, ctx) {
    const { conn, store } = ctx;
    page.classList.add('page-scroll');

    // ---------------------------------------------------------- status
    const lamp = h('span.lamp');
    const connText = h('span', 'Not connected');
    const hmd = h('span', '–');
    const mode = h('span', '–');
    const ctrlBody = h('tbody');
    const capInfo = h('span', { style: { wordBreak: 'break-word' } }, '-');
    const bindInfo = h('span', '-');
    const statusBox = h('fieldset', h('legend', 'Headset'),
      h('div.statgrid',
        h('span.k', 'SteamVR:'), h('span.row', lamp, connText),
        h('span.k', 'HMD:'), hmd,
        h('span.k', 'Panel:'), mode,
        h('span.k', 'Capture:'), capInfo,
        h('span.k', 'Bindings:'), bindInfo),
      h('div.gridwrap', { style: { marginTop: '8px' } },
        h('table.grid', h('thead', h('tr', h('th', 'Device'), h('th', 'Type'), h('th', 'Battery'))), ctrlBody)),
      h('div.row.wrap', { style: { marginTop: '8px' } },
        h('button', { onclick: () => cmd('vr.recenter', 'Recentered.') }, 'Recenter panel'),
        h('button', { title: 'Capture what you see in the headset', onclick: () => cmd('vr.capture.now', null, () => loadCaptures()) }, 'Capture VR view'),
        h('button', { onclick: () => cmd('capture.desktop', null, () => loadCaptures()) }, 'Capture desktop'),
        h('button', {
          title: "Opens SteamVR's controller binding editor for Connor on your desktop",
          onclick: () => cmd('vr.open_bindings', 'Opening the binding editor on the desktop...'),
        }, 'Edit bindings (desktop)'),
        h('button', {
          title: "Opens SteamVR's controller binding editor for Connor inside the headset",
          onclick: () => conn.request('vr.open_bindings', { desktop: false }).catch(() => {}),
        }, 'Edit bindings (in VR)')));

    function renderStatus(st, vr) {
      const s = vr || {};
      const connected = !!(st && st.connected) || !!s.connected;
      lamp.className = 'lamp' + (connected ? ' on' : '');
      connText.textContent = connected ? 'Connected' : 'Not connected (Connor never starts SteamVR on its own)';
      hmd.textContent = (st && st.hmd) || s.hmd || '–';
      const pv = st && st.panel_visible !== undefined ? st.panel_visible : store.get('vr.panel_visible');
      mode.textContent = `${(st && st.panel_mode) || store.get('vr.panel_mode') || '–'}${pv === false ? ' (hidden)' : ''}`;
      const src = st || s;
      if (connected) {
        const via = src.capture_via ? `last photo via ${src.capture_via === 'd3d11_mirror' ? 'headset view (GPU)' : src.capture_via === 'vr_view_window' ? 'VR View window' : 'FAILED'}` : 'no photo yet';
        capInfo.textContent = `${via}${src.mirror ? ` · mirror: ${src.mirror}` : ''}`;
        bindInfo.textContent = src.app_identified
          ? `"Connor" in SteamVR Controller Bindings${src.dashboard ? ' + dashboard' : ''}`
          : 'not identified (bindings under a generated name)';
      } else {
        capInfo.textContent = '-';
        bindInfo.textContent = '-';
      }
      const ctrls = (st && st.controllers) || s.controllers || [];
      clear(ctrlBody);
      if (!ctrls.length) ctrlBody.append(h('tr', h('td', { colspan: 3, class: 'dim' }, connected ? 'No controllers detected.' : 'No devices.')));
      for (const c of ctrls) {
        const b = c.battery;
        const pct = b === null || b === undefined ? null : Math.round(b <= 1 ? b * 100 : b);
        ctrlBody.append(h('tr',
          h('td', c.role || '?', c.index !== undefined && c.index !== null ? h('span.dim', ` #${c.index}`) : null),
          h('td', c.type || ''),
          h('td', pct === null ? h('span.dim', '–') : h('div.row',
            h(`div.meter${pct < 15 ? '.err' : pct < 35 ? '.warn' : ''}`, { style: { minWidth: '70px', height: '13px' } }, h('div', { style: { width: `${pct}%` } })),
            `${pct}%`))));
      }
    }
    let vrStatus = null;
    store.watch('vrStatus', s => { vrStatus = s; renderStatus(s, store.state.vr); });
    store.watch('state', s => renderStatus(vrStatus, s.vr));

    // ---------------------------------------------------------- panel
    const enabled = h('input', { type: 'checkbox' });
    bindSetting(store, enabled, 'vr.enabled');
    // visibility goes through the VR service (applies live + persists); settings.update as fallback
    const visible = h('input', { type: 'checkbox' });
    const syncVisible = () => {
      const st = vrStatus && vrStatus.panel_visible !== undefined ? vrStatus.panel_visible : store.get('vr.panel_visible');
      visible.checked = st !== false;
      visible.disabled = !store.settings;
    };
    store.watch('settings', syncVisible);
    store.watch('vrStatus', syncVisible);
    visible.addEventListener('change', async () => {
      const want = visible.checked;
      try { await conn.request('vr.panel.visible', { visible: want }); }
      catch (e) {
        if (isUnavailable(e)) store.patch('vr.panel_visible', want).catch(() => {});
        else { ctx.toast(e.message, 'warn'); syncVisible(); }
      }
    });
    const modes = ['wrist', 'follow', 'world'].map(v => h('input', { type: 'radio', name: 'vr-mode', value: v }));
    bindRadios(store, modes, 'vr.panel_mode');
    const hands = ['left', 'right'].map(v => h('input', { type: 'radio', name: 'vr-hand', value: v }));
    bindRadios(store, hands, 'vr.panel_hand');
    const width = h('input', { type: 'range', min: 15, max: 80, step: 1 });
    const widthVal = h('span.val');
    store.watch('settings', s => {
      const cm = Math.round(((s.vr && s.vr.panel_width_m) || 0.32) * 100);
      if (document.activeElement !== width) width.value = cm;
      widthVal.textContent = `${cm} cm`;
      width.disabled = false;
    });
    width.addEventListener('input', () => { widthVal.textContent = `${width.value} cm`; });
    width.addEventListener('change', () => store.patch('vr.panel_width_m', +width.value / 100).catch(() => {}));

    // live slider bound to a numeric setting: patches while dragging (throttled) so the
    // wrist panel moves in the headset as you drag
    // live (optional): called with the number while the knob moves, and with null once it is let go
    function slider(path, min, max, step, fmt, dflt, scale = 1, live = null, valWidth = '64px') {
      const el = h('input', { type: 'range', min, max, step });
      const val = h('span.val', { style: { width: valWidth } });
      const show = v => { val.textContent = fmt(v); };
      store.watch('settings', () => {
        const raw = store.get(path);
        const v = (raw === undefined || raw === null ? dflt : raw) * scale;
        if (document.activeElement !== el) el.value = v;
        show(document.activeElement === el ? +el.value : v);
        el.disabled = !store.settings;
      });
      let last = 0, timer = null;
      const commit = () => {
        clearTimeout(timer);
        timer = null;
        last = Date.now();
        const v = +el.value / scale;
        if (Math.abs(v - (store.get(path) ?? dflt)) > 1e-9) store.patch(path, v).catch(() => {});
      };
      el.addEventListener('input', () => {
        show(+el.value);
        if (live) live(+el.value / scale);
        if (Date.now() - last > 120) commit();
        else if (!timer) timer = setTimeout(commit, 120);
      });
      el.addEventListener('change', () => { commit(); if (live) live(null); });
      return h('div.slider-row', el, val);
    }
    const fade = h('input', { type: 'checkbox' });
    bindSetting(store, fade, 'vr.wrist_fade');
    // where the panel sits on the wrist is set in VR (grab it and let go); Reset writes the starting
    // position back. The same numbers as core/connor/vr/mathutil.py WRIST_DEFAULT: a test compares them.
    const WRIST_DEFAULT = { wrist_x_cm: 0, wrist_y_cm: 6, wrist_z_cm: 8, wrist_pitch_deg: -50, wrist_yaw_deg: 0, wrist_roll_deg: 0 };
    const resetWrist = h('button', { title: 'Put the wrist panel back where it started', disabled: true,
      onclick: () => store.patchMany({ vr: { ...WRIST_DEFAULT } }).catch(() => {}) }, 'Reset position');
    store.watch('settings', s => { resetWrist.disabled = !s || Object.entries(WRIST_DEFAULT).every(([k, v]) => ((s.vr || {})[k] ?? v) === v); });
    const wristBox = h('fieldset', h('legend', 'Wrist panel'),
      h('div.form',
        h('label', 'Width:'), slider('vr.wrist_width_m', 10, 50, 1, v => `${Math.round(v)} cm`, 0.22, 100),
        h('label', 'Fade:'), h('label.check', fade, 'Fade the panel when I\'m not looking at it'),
        h('label', 'Position:'), h('div.row', resetWrist, h('span.dim', 'Back to where it started'))),
      h('div.hint', { style: { marginTop: '8px' } },
        'In VR: hold grip with your other hand near the wrist panel and move or rotate it. The new position is saved when you let go. ',
        'How far the panel fades is in the Advanced tab.'));

    const popups = h('input', { type: 'checkbox' });
    bindSetting(store, popups, 'vr.popup_cards');
    const popSecs = slider('vr.popup_seconds', 2, 60, 1, v => `${Math.round(v)} s`, 8);      // the one card time: the Overlay tab has it too
    const popupBox = h('fieldset', h('legend', 'Answer pop-ups'),
      h('div.form',
        h('label', 'Pop-ups:'), h('label.check', popups, 'Show answer cards (prices, weather, songs, images...) in front of me'),
        h('label', 'Visible for:'), popSecs,
        h('label', ''), h('div.hint', 'Also how long cards stay on the desktop overlay. Where they float is set in the Subtitles and cards box below.')));

    // ---------------------------------------------------------- where subtitles and cards float
    // The drawing follows the knob at once (liveVals), the settings follow it a moment later (the slider patches
    // while dragging), and the headset follows the settings: a subtitle block or a card that is up moves with them.
    const liveVals = {};
    const placeOf = key => key in liveVals ? liveVals[key] : store.get(`vr.${key}`);
    const frameSub = h('div.vp-sub', h('div.vp-said', 'Subtitles'), h('div.vp-reply'));
    const frameCard = h('div.vp-card', 'Card');
    const frame = h('div.vp-frame', h('div.vp-eye'), h('span.vp-eye-label', 'Eye level'), frameSub, frameCard);
    const putBox = (el, r) => {
      el.style.left = `${r.left.toFixed(2)}%`; el.style.top = `${r.top.toFixed(2)}%`;
      el.style.width = `${r.width.toFixed(2)}%`; el.style.height = `${r.height.toFixed(2)}%`;
    };
    function drawPlace() {
      const v = {};
      for (const g of Object.values(VR_PLACE)) for (const [k, [d]] of Object.entries(g)) v[k] = placeOf(k) ?? d;
      const b = previewBoxes(v);
      putBox(frameSub, b.subtitles); putBox(frameCard, b.card);
      frameSub.firstChild.style.height = `${(b.saidShare * 100).toFixed(2)}%`;
    }
    store.watch('settings', drawPlace);
    function placeSlider(group, key) {
      const [dflt, lo, hi] = VR_PLACE[group][key];
      const kind = key.endsWith('_pct') ? 'size' : key.endsWith('_height_m') ? 'height' : 'distance';
      const scale = kind === 'size' ? 1 : 100;                                   // metres on the screen as centimetres
      const fmt = kind === 'size' ? v => `${Math.round(v)}%` : kind === 'height' ? heightWords : v => `${Math.round(v)} cm`;
      const rnd = v => Math.round(v * scale * 1000) / 1000;
      const row = slider(`vr.${key}`, rnd(lo), rnd(hi), kind === 'height' ? 1 : 5, fmt, dflt, scale,
        v => { if (v === null) delete liveVals[key]; else liveVals[key] = v; drawPlace(); }, '84px');
      row.querySelector('input').dataset.key = key;
      return row;
    }
    function placeGroup(group, legend, topOrMiddle, resetLabel) {
      const dflts = Object.fromEntries(Object.entries(VR_PLACE[group]).map(([k, [d]]) => [k, d]));
      const [hKey, dKey, sKey] = Object.keys(dflts);
      const reset = h('button', { title: 'Put these back where they started', disabled: true,
        onclick: () => store.patchMany({ vr: { ...dflts } }).catch(() => {}) }, resetLabel);
      store.watch('settings', s => { reset.disabled = !s || Object.entries(dflts).every(([k, d]) => ((s.vr || {})[k] ?? d) === d); });
      return h('fieldset', h('legend', legend),
        h('div.form',
          h('label', 'Height:'), placeSlider(group, hKey),
          h('label', 'Distance:'), placeSlider(group, dKey),
          h('label', 'Size:'), placeSlider(group, sKey),
          h('label', ''), h('div.row', reset, h('span.dim', topOrMiddle))));
    }
    const placeBox = h('fieldset', h('legend', 'Subtitles and cards'),
      h('div.vplace',
        h('div.vp-controls',
          placeGroup('subtitles', 'Subtitles', 'Height is where the top edge is', 'Reset subtitles'),
          placeGroup('cards', 'Answer cards', 'Height is where the middle is', 'Reset cards')),
        h('div.vp-side', frame,
          h('div.hint', { style: { marginTop: '6px' } },
            'A drawing of what you see with the headset on: the dashed line is eye level. Closer looks bigger. ',
            'What is on show moves in the headset as you drag.'))));
    drawPlace();

    const wristOnly = [h('label', 'Wrist:'), h('div.row', h('label.check', hands[0], 'Left hand'), h('label.check', hands[1], 'Right hand'))];
    const widthRow = [h('label', 'Width:'), h('div.slider-row', width, widthVal)];
    const panelBox = h('fieldset', h('legend', 'Panel'),
      h('div.form',
        h('label', 'VR support:'), h('label.check', enabled, 'Enable VR overlay when SteamVR is running'),
        h('label', 'Visible:'), h('label.check', visible, 'Show the Connor panel'),
        h('label', 'Placement:'), h('div.row',
          h('label.check', modes[0], 'On wrist'), h('label.check', modes[1], 'Follow view'), h('label.check', modes[2], 'Fixed in world')),
        ...wristOnly, ...widthRow),
      h('div.hint', { style: { marginTop: '8px' } }, 'The panel is rendered at 1024×1280 and drawn as a SteamVR overlay.'));
    store.watch('settings', s => {
      const onWrist = !s.vr || (s.vr.panel_mode || 'wrist') === 'wrist';
      [...wristOnly, wristBox].forEach(e => e.classList.toggle('hidden', !onWrist));
      widthRow.forEach(e => e.classList.toggle('hidden', onWrist));
    });

    // ---------------------------------------------------------- capture
    const gesture = h('input', { type: 'checkbox' });
    bindSetting(store, gesture, 'vr.gesture_capture');
    const autoAsk = h('input', { type: 'checkbox' });
    bindSetting(store, autoAsk, 'vr.capture_auto_ask');

    const captureBox = h('fieldset', h('legend', 'Hand-frame capture'),
      h('div.form',
        h('label', 'Gesture:'), h('label.check', gesture, 'Snap a picture when I frame something with both hands (L-shapes)'),
        h('label', 'After the shot:'), h('label.check', autoAsk, 'Ask Connor right away (otherwise just ask by voice: "what is this?")')),
      h('div.hint', { style: { marginTop: '8px' } },
        'The photo is the rectangle your hands make. It stays attached to your next voice question for 2 minutes. ',
        'How long to hold steady, how far the photo shrinks inward and what Connor is asked right away are in the Advanced tab.'));

    // ---------------------------------------------------------- startup
    // Registration needs a running SteamVR; on failure show why and revert the checkbox.
    const launch = h('input', { type: 'checkbox' });
    const launchMsg = h('div.note.err.hidden', { style: { marginTop: '8px' } });
    const syncLaunch = () => { launch.checked = !!store.get('vr.launch_with_steamvr'); launch.disabled = !store.settings; };
    store.watch('settings', syncLaunch);
    launch.addEventListener('change', async () => {
      const enable = launch.checked;
      launch.disabled = true;
      launchMsg.classList.add('hidden');
      try {
        await conn.request('vr.register_autolaunch', { enable }, { timeout: 20000 });
        ctx.toast(enable ? 'Connor will start with SteamVR.' : 'Connor will no longer start with SteamVR.', 'info');
      } catch (e) {
        launchMsg.textContent = isUnavailable(e)
          ? 'Could not change this: the VR service is not available.'
          : `Could not change this: ${e.message}`;
        launchMsg.classList.remove('hidden');
      } finally {
        syncLaunch();
      }
    });
    const startupBox = h('fieldset', h('legend', 'Startup'),
      h('label.check', launch, 'Start Connor automatically when SteamVR starts'),
      launchMsg,
      h('div.note.warn', { style: { marginTop: '8px' } },
        'SteamVR will then start Connor every time SteamVR launches (Connor is registered as a SteamVR overlay app). ',
        'Connor itself never starts SteamVR. Turn this off here or in ',
        h('span.path', 'SteamVR → Settings → Startup / Shutdown → Choose Startup Overlay Apps'), '.'));

    // ---------------------------------------------------------- captures
    const grid = h('div.gallery-grid');
    const capStatus = h('div.dim', 'No captures yet.');
    const capTotal = h('span.dim', { style: { marginLeft: 'auto' } });
    const deleteAll = h('button.small', { title: 'Erase every stored capture from the disk', onclick: () => deleteAllCaptures() }, 'Delete all captures');
    const capBox = h('fieldset', h('legend', 'Recent captures'),
      h('div.row.wrap', { style: { marginBottom: '8px' } },
        h('button.small', { onclick: () => loadCaptures() }, 'Refresh'),
        h('span.dim', 'Frame something in VR, press the capture hotkey, or use "Capture desktop". Right-click a capture to delete it.'),
        capTotal, deleteAll),
      capStatus, grid);

    /** How many captures there are and how much disk they take (the whole store, not just the 24 shown). */
    async function loadTotal() {
      try {
        const t = await conn.request('vr.capture.stats');
        capTotal.textContent = t && t.count ? `${t.count} capture${t.count === 1 ? '' : 's'} · ${diskText(t.bytes)} on disk` : '';
        deleteAll.disabled = !(t && t.count);
      } catch {
        capTotal.textContent = '';
        deleteAll.disabled = false;      // an older core can't say; the click will tell
      }
    }

    async function deleteCaptures(ids) {
      try {
        const r = await conn.request('vr.capture.delete', { ids });
        if (r && r.deleted && r.deleted.length) ctx.toast(`Capture deleted${r.cancelled ? '. It was waiting for your question; that is cancelled.' : '.'}`, 'info');
        else ctx.toast(r && r.failed && r.failed.length ? 'Could not delete that capture. Windows says it is in use.' : 'That capture is already gone.', 'warn');
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Deleting captures is unavailable right now.' : e.message, 'warn');
      }
      loadCaptures();
    }

    async function deleteAllCaptures() {
      let t;
      try { t = await conn.request('vr.capture.stats'); } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Deleting captures is unavailable right now.' : e.message, 'warn');
        return;
      }
      const n = (t && t.count) || 0;
      if (!n) { ctx.toast('There are no captures to delete.', 'info'); loadCaptures(); return; }
      if (!window.confirm(`Delete all ${n} capture${n === 1 ? '' : 's'}?\n\nThis erases ${n === 1 ? 'it' : 'them'} from the disk (${diskText(t.bytes)}) and can’t be undone. A capture waiting for your question is cancelled, and chat cards that show them will say “Image deleted”.`)) return;
      try {
        const r = await conn.request('vr.capture.delete', { all: true });
        const k = (r && r.deleted && r.deleted.length) || 0;
        ctx.toast(`Deleted ${k} capture${k === 1 ? '' : 's'}, freed ${diskText(r && r.bytes)}.`, 'info');
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Deleting captures is unavailable right now.' : e.message, 'warn');
      }
      loadCaptures();
    }

    // The right-click menu of a capture (the same look as the chat's message menu).
    let menu = null;
    const closeMenu = () => { if (menu) { menu.remove(); menu = null; } };
    function openMenu(x, y, items) {
      closeMenu();
      menu = h('div.ctxmenu', { role: 'menu' }, items.map(([label, run]) =>
        h('button', { role: 'menuitem', onclick: () => { closeMenu(); run(); } }, label)));
      document.body.append(menu);
      const r = menu.getBoundingClientRect();
      menu.style.left = `${Math.max(2, Math.min(x, window.innerWidth - r.width - 2))}px`;
      menu.style.top = `${Math.max(2, Math.min(y, window.innerHeight - r.height - 2))}px`;
      menu.querySelector('button').focus();
    }
    document.addEventListener('mousedown', e => { if (menu && !menu.contains(e.target)) closeMenu(); }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMenu(); });
    window.addEventListener('blur', closeMenu);

    async function loadCaptures() {
      loadTotal();
      try {
        const r = await conn.request('capture.list');
        const caps = ((r && r.captures) || []).slice().sort((a, b) => (b.ts || 0) - (a.ts || 0)).slice(0, 24);
        clear(grid);
        capStatus.textContent = caps.length ? '' : 'No captures yet.';
        capStatus.className = 'dim';
        for (const c of caps) {
          const src = safeImg(c.url);
          const im = h('img', { src: src || '', alt: c.capture_id, loading: 'lazy' });
          im.addEventListener('click', () => openLightbox(c.url, `Capture ${c.capture_id}`));
          const ask = () => ctx.attachCapture && ctx.attachCapture(c.capture_id, c.url);
          const del = h('button.small.capdel', { title: 'Delete this capture from the disk', 'aria-label': `Delete capture ${c.capture_id}`,
            onclick: () => deleteCaptures([c.capture_id]) }, 'Delete');
          const fig = h('figure', { 'data-capture': c.capture_id }, im, h('figcaption',
            h('span.grow', `${c.source || ''} · ${fmtDateTime(c.ts)}`),
            h('button.small', { title: 'Attach to the next chat message', onclick: ask }, 'Ask…'), del));
          fig.addEventListener('contextmenu', e => {
            e.preventDefault();
            openMenu(e.clientX, e.clientY, [['Open', () => openLightbox(c.url, `Capture ${c.capture_id}`)], ['Ask about this…', ask],
              ['Delete this capture', () => deleteCaptures([c.capture_id])]]);
          });
          grid.append(fig);
        }
      } catch (e) {
        capStatus.textContent = isUnavailable(e) ? 'Capture list unavailable.' : `Could not load captures: ${e.message}`;
        capStatus.className = 'unavailable';
      }
    }
    conn.on('vr.capture', () => { if (page.classList.contains('active')) loadCaptures(); });
    conn.on('vr.capture.deleted', () => { if (page.classList.contains('active')) loadCaptures(); });   // from another window, a tool or a script too

    async function cmd(type, okMsg, after) {
      try {
        await conn.request(type);
        if (okMsg) ctx.toast(okMsg, 'info');
        if (after) after();
      } catch (e) {
        ctx.toast(isUnavailable(e) ? `${type} is unavailable right now.` : e.message, 'warn');
      }
    }

    page.append(
      h('div.cols', h('div', statusBox, startupBox, popupBox), h('div', panelBox, wristBox, captureBox)),
      placeBox, capBox);

    this._place = placeBox;
    this._onShow = () => {
      loadCaptures();
      conn.request('vr.status.get').then(r => { if (r) store._set('vrStatus', r); }).catch(() => {});
    };
  },

  show() { if (this._onShow) this._onShow(); },

  /** switchTab('vrplace'): the Subtitles and cards box, again once what is above it has its height. */
  open(place) {
    if (place !== 'place' || !this._place) return;
    const go = () => this._place.scrollIntoView({ block: 'start' });
    go();
    setTimeout(go, 500);
  },
};
