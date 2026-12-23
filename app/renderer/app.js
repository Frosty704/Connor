// Desktop UI entry point.
import { Connection } from './ws.js';
import { Store, toast } from './store.js';
import { h, $, $$, clear } from './dom.js';
import chatTab from './tabs/chat.js';
import voiceTab from './tabs/voice.js';
import vrTab from './tabs/vr.js';
import overlayTab from './tabs/overlay.js';
import keysTab from './tabs/keys.js';
import memoryTab from './tabs/memory.js';
import personasTab from './tabs/personas.js';
import generalTab from './tabs/general.js';
import advancedTab from './tabs/advanced.js';
import logTab from './tabs/log.js';
import modulesTab from './tabs/modules.js';
import { moduleDefs, moduleDef, startUserModules } from './modules/index.js';
import { applyCachedTheme, applyTheme } from './theme.js';
import { ttsCell, connorCell, shortVoice } from './statusinfo.js';
import { markGone } from './capgone.js';

// Things you use, Connor's senses and displays, then Personas, then whatever modules bring (shown
// only while their module runs), then setup. A module tab is {id, label, mount(page, ctx), show?(),
// before?} from its renderer file (defineModule({tab}), or {tabs: [...]} for more than one).
// `before` puts it ahead of another tab; without it, it sits just before Modules.
const FRONT_TABS = [chatTab, memoryTab, voiceTab, vrTab, overlayTab];
const BACK_TABS = [modulesTab, generalTab, keysTab, advancedTab, logTab];
// Places inside a tab, by their own name: id -> [tab, what its open() gets]. Links, --tab and the
// screenshot tool use these. Both were tabs once.
const PLACES = { bindings: ['advanced', 'bindings'], discord: ['chat', 'discord'], colors: ['general', 'colors'], confirmations: ['general', 'confirmations'], vrplace: ['vr', 'place'] };
const tabsOf = d => (d ? [...(d.tabs || []), ...(d.tab ? [d.tab] : [])] : []);
const MODULE_TABS = moduleDefs().flatMap(d => tabsOf(d).map(t => ({ ...t, module: d.id })));
const TABS = [...FRONT_TABS, personasTab, ...MODULE_TABS, ...BACK_TABS];

const params = new URLSearchParams(location.search);
const bridge = window.connor || null;
const conn = new Connection({ role: 'ui' });
const store = new Store(conn);
const tabs = new Map();
let activeTab = null;

const ctx = { conn, store, toast, switchTab, setTabAlert, setTabCount, tabActive: id => activeTab === id, bridge };
window.__connor = ctx; // handy in DevTools

// ------------------------------------------------------------------ title bar
function initTitlebar() {
  const wc = bridge && bridge.windowControls;
  if (!wc) { $('#wctl').classList.add('hidden'); return; }
  $$('#wctl [data-wc]').forEach(b => b.addEventListener('click', () => wc[b.dataset.wc]()));
  const maxBtn = $('#wctl [data-wc=maximize]');
  const setMax = m => { maxBtn.textContent = m ? '2' : '1'; maxBtn.title = m ? 'Restore' : 'Maximize'; };
  wc.isMaximized().then(setMax).catch(() => {});
  wc.onMaximized(setMax);
  $('#titlebar').addEventListener('dblclick', e => { if (!e.target.closest('.wctl')) wc.maximize(); });
  window.addEventListener('blur', () => document.body.classList.add('inactive'));
  window.addEventListener('focus', () => document.body.classList.remove('inactive'));
}

function badge(left, right, cls = '') {
  return h(`span.badge${cls ? '.' + cls : ''}`, h('b', left), h('i', right));
}

// ------------------------------------------------------------------ tabs
function addTab(t, before = null) {
  const btn = h('button.tab', { role: 'tab', dataset: { tab: t.id }, onclick: () => switchTab(t.id) }, t.label);
  const page = h(`div.page${t.flex ? '.flex' : ''}`, { dataset: { tab: t.id } });
  if (before) { before.btn.before(btn); before.page.before(page); } else { $('#tabs').append(btn); $('#panels').append(page); }
  const rec = { def: t, btn, page, mounted: false, module: t.module || null };
  tabs.set(t.id, rec);
  if (rec.module) btn.classList.add('hidden');      // module tabs: mounted when their module runs
  else mountTab(rec);
  return rec;
}

function initTabs() {
  for (const t of TABS) addTab(t, t.before ? tabs.get(t.before) : null);
  initTabStrip();
  store.watch('modules', syncModuleTabs);
  // user modules (loaded at runtime) can bring a tab too: add / drop it live
  window.addEventListener('connor:module-defined', e => {
    const id = e.detail && e.detail.id;
    const want = tabsOf(id && moduleDef(id));
    for (const rec of [...tabs.values()]) {
      if (rec.module === id && !want.some(t => t.id === rec.def.id)) {
        if (activeTab === rec.def.id) switchTab('modules');
        rec.btn.remove(); rec.page.remove(); tabs.delete(rec.def.id);
      }
    }
    for (const t of want) if (!tabs.has(t.id)) addTab({ ...t, module: id }, tabs.get(t.before) || tabs.get('modules'));
    syncModuleTabs();
  });
  // Ctrl+Tab cycles the visible tabs, like old property sheets (in the order they're shown)
  window.addEventListener('keydown', e => {
    if (e.ctrlKey && e.key === 'Tab') {
      e.preventDefault();
      const ids = [...$('#tabs').children].filter(b => !b.classList.contains('hidden')).map(b => b.dataset.tab);
      const i = ids.indexOf(activeTab);
      switchTab(ids[(i + (e.shiftKey ? ids.length - 1 : 1)) % ids.length]);
    }
  });
}

/** Too many tabs for the window: the strip scrolls, with the little arrow pair of a Win2k tab
 *  control at its end. Nothing is clipped out of reach, and the active tab stays in view. */
function initTabStrip() {
  const strip = $('#tabs');
  const spin = $('#tabspin');
  const [back, fwd] = spin.children;
  const sync = () => {
    const room = strip.clientWidth + (spin.classList.contains('hidden') ? 0 : spin.offsetWidth);
    const over = strip.scrollWidth > room + 1;
    spin.classList.toggle('hidden', !over);
    if (!over) strip.scrollLeft = 0;
    back.disabled = strip.scrollLeft <= 0;
    fwd.disabled = strip.scrollLeft + strip.clientWidth >= strip.scrollWidth - 1;
  };
  const step = dir => { strip.scrollLeft += dir * Math.max(80, strip.clientWidth * 0.6); };
  back.addEventListener('click', () => step(-1));
  fwd.addEventListener('click', () => step(1));
  strip.addEventListener('scroll', sync);
  strip.addEventListener('wheel', e => {
    if (spin.classList.contains('hidden')) return;
    e.preventDefault();
    strip.scrollLeft += e.deltaY || e.deltaX;
  }, { passive: false });
  new ResizeObserver(sync).observe(strip);
  new MutationObserver(sync).observe(strip, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });
  sync();
}

function mountTab(rec) {
  if (rec.mounted) return;
  rec.mounted = true;
  try { rec.def.mount(rec.page, ctx); } catch (e) {
    console.error(`mount ${rec.def.id} failed`, e);
    rec.page.append(h('div.note.err', `This tab failed to load: ${e.message}`));
  }
}

/** Show a module's tab only while the module runs (mounted on first appearance). */
function syncModuleTabs() {
  for (const rec of tabs.values()) {
    if (!rec.module) continue;
    const on = store.moduleRunning(rec.module);
    if (on) mountTab(rec);
    rec.btn.classList.toggle('hidden', !on);
    if (!on && activeTab === rec.def.id) switchTab('modules');
  }
  if (pendingTab && tabs.has(pendingTab) && !tabs.get(pendingTab).btn.classList.contains('hidden')) {
    const t = pendingTab;
    pendingTab = null;
    switchTab(t);
  }
}

let pendingTab = null;      // a module tab asked for before the module list arrived

function switchTab(asked) {
  const [target, place] = PLACES[asked] || [asked, null];
  let id = target;
  const want = tabs.get(id);
  if (want && want.module && want.btn.classList.contains('hidden')) {
    if (!store.modules) pendingTab = id;      // not known yet: open it once the module list is in
    id = 'chat';
  }
  if (!tabs.has(id)) id = 'chat';
  for (const [tid, t] of tabs) {
    const on = tid === id;
    t.btn.classList.toggle('active', on);
    t.page.classList.toggle('active', on);
  }
  activeTab = id;
  setTabAlert(id, false);
  const t = tabs.get(id);
  t.btn.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  if (t.def.show) { try { t.def.show(); } catch (e) { console.error(e); } }
  if (place && t.def.open) { try { t.def.open(place); } catch (e) { console.error(e); } }
}

function setTabAlert(id, on) {
  const t = tabs.get(id);
  if (!t) return;
  if (on && id === activeTab) return;
  let a = t.btn.querySelector('.alert');
  if (on && !a) t.btn.append(h('span.alert'));
  if (!on && a) a.remove();
}

/** What is unread behind a tab, as a number on it. Unlike the alert mark it stays until read. */
function setTabCount(id, n) {
  const t = tabs.get(id);
  if (!t) return;
  let c = t.btn.querySelector('.unread');
  if (!n) { if (c) c.remove(); return; }
  if (!c) { c = h('span.unread'); t.btn.append(c); }
  c.textContent = n > 99 ? '99+' : String(n);
}

// ------------------------------------------------------------------ status bar
function initStatusbar() {
  const lamp = () => h('span.lamp');
  const coreLamp = lamp(), coreText = h('span', 'Starting…');
  const L = { listening: lamp(), thinking: lamp(), speaking: lamp() };
  const sttText = h('span', '–'), sttLamp = lamp();
  const ttsText = h('span', '–'), ttsLamp = lamp();
  const ttsCellEl = h('div.sb', { title: 'Speech output' }, ttsLamp, h('span.pixel', 'TTS'), ttsText);
  const vrText = h('span', 'Offline'), vrLamp = lamp();
  const hint = h('span', '');
  const hfLamp = lamp();
  const hfLabel = h('span.pixel', { style: { color: 'inherit' } }, 'Hands-free');
  const handsFree = h('div.sb.handsfree.hidden', { title: 'Hands-free listening is on (continuous talk mode)' }, hfLamp, hfLabel);
  const clock = h('span');
  const sb = $('#statusbar');
  sb.append(
    h('div.sb', { title: 'Connection to the Connor core' }, coreLamp, coreText),
    h('div.sb', h('div.lamps',
      h('span', L.listening, h('span.pixel', 'Listen')),
      h('span', L.thinking, h('span.pixel', 'Think')),
      h('span', L.speaking, h('span.pixel', 'Speak')))),
    handsFree,
    h('div.sb', { title: 'Speech recognition' }, sttLamp, h('span.pixel', 'STT'), sttText),
    ttsCellEl,
    h('div.sb', { title: 'SteamVR' }, vrLamp, h('span.pixel', 'VR'), vrText),
    connorCell(conn, toast),
    h('div.sb.grow', hint),
    h('div.sb.clock', clock, h('span.sizegrip', 'o')));

  const tb = $('#tbadges');
  // Demo mode starts no core (main.js DEMO_ONLY), so there is no connection to report. With --attach there is.
  const sampleOnly = !!params.get('demo') && !(bridge && bridge.attach);
  const renderBadges = () => {
    clear(tb);
    const st = conn.status;
    if (!sampleOnly) tb.append(badge('core', st === 'open' ? 'online' : st === 'dead' ? 'stopped' : 'wait', st === 'open' ? '' : st === 'dead' ? 'bad' : 'off'));
    if (bridge && bridge.attach) tb.append(badge('mode', 'attach', 'warn'));
    if (params.get('demo')) tb.append(badge('mode', 'demo', 'warn'));
  };

  conn.onStatus(({ status, core }) => {
    coreLamp.className = sampleOnly ? 'lamp' : 'lamp ' + (status === 'open' ? 'on' : status === 'dead' ? 'err' : 'warn');
    coreText.textContent = sampleOnly ? 'Demo, sample data' : { open: 'Connected', connecting: 'Connecting…', closed: 'Reconnecting…',
      waiting: 'Starting core…', dead: 'Core stopped' }[status] || status;
    renderBadges();
    renderInfobar(status, core);
    if (status === 'dead') {
      store._set('state', { listening: false, thinking: false, speaking: false, continuous: false, hearing: false,
        vr: { connected: false }, stt_ready: false, tts_ready: false });
    }
  });

  store.watch('state', s => {
    for (const k of Object.keys(L)) L[k].className = 'lamp' + (s[k] ? ' on' : '');
    // voice activation: LISTEN amber while waiting for the wake word, green once activated
    const wake = s.wake || 'off';
    if (!s.listening && wake === 'waiting') L.listening.className = 'lamp warn';
    if (!s.listening && wake === 'blocked') L.listening.className = 'lamp err';
    sttLamp.className = 'lamp' + (s.stt_ready ? ' on' : '');
    ttsLamp.className = 'lamp' + (s.tts_ready ? ' on' : '');
    const vr = s.vr || {};
    vrLamp.className = 'lamp' + (vr.connected ? ' on' : '');
    vrText.textContent = vr.connected ? 'Connected' : 'Offline';
    const wakeOn = ['waiting', 'active', 'blocked'].includes(wake);
    const st = store.settings || {};
    const word = ((st.stt && st.stt.wake_word) || (st.general && st.general.assistant_name) || 'Connor').trim();
    handsFree.classList.toggle('hidden', !(s.continuous || wakeOn));
    hfLabel.textContent = wakeOn ? 'Wake word' : 'Hands-free';
    handsFree.title = wakeOn ? `Voice activated: say "${word}", then your request` : 'Hands-free listening is on (continuous talk mode)';
    hfLamp.className = 'lamp' + (wakeOn ? (wake === 'active' ? ' on' : wake === 'blocked' ? ' err' : ' warn') : s.hearing ? ' on' : '');
    hfLamp.title = wakeOn ? { waiting: 'Waiting for the wake word', active: 'Activated', blocked: 'Blocked (Azure engine)' }[wake]
      : s.hearing ? 'Hearing you' : 'Waiting for speech';
    hint.textContent = s.hearing ? 'Hearing you…' : s.listening ? 'Listening…' : s.thinking ? 'Thinking…'
      : s.speaking ? 'Speaking…' : wake === 'waiting' ? `Say "${word}" to talk` : wake === 'blocked' ? 'Voice activation can’t run (Voice tab)'
      : s.continuous ? 'Hands-free: just start talking' : '';
  });
  store.watch('settings', s => {
    const stt = s.stt || {};
    sttText.textContent = stt.engine === 'azure' ? `azure · ${stt.azure_language}`
      : stt.engine === 'webspeech' ? `browser · ${stt.azure_language}`
        : stt.engine === 'parakeet' ? 'parakeet · cpu' : stt.engine === 'parakeet_gpu' ? 'parakeet · gpu' : `whisper · ${stt.whisper_model}`;
    drawTts();
  });
  // The TTS cell shows the voice that really speaks (statusinfo.js ttsCell): what the core says would speak now
  // (tts.status, with the Connor voice's own engine applied), then what really played last (tts.voice, newer than the
  // status it follows), and only before the core has said anything the Voice tab's choice. Settings alone would be
  // wrong whenever a Connor voice speaks with its own engine.
  let spoke = null;
  function drawTts() {
    const c = ttsCell((store.settings && store.settings.tts) || {}, store.ttsStatus, spoke);
    ttsText.textContent = c.text;
    ttsCellEl.title = c.title;
  }
  store.watch('ttsVoice', v => { spoke = v && v.provider ? v : null; drawTts(); });
  store.watch('ttsStatus', () => { spoke = null; drawTts(); });      // a status is newer than the last voice heard
  conn.onStatus(({ status }) => { if (status === 'open') conn.request('tts.status', {}, { timeout: 5000 }).then(s => store._set('ttsStatus', s)).catch(() => {}); });

  const tick = () => { clock.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); };
  tick();
  setInterval(tick, 10_000);
}

export { shortVoice };

// ------------------------------------------------------------------ info bar (core died / service errors)
let serviceErrorsDismissed = false;
function renderInfobar(status, core) {
  const bar = $('#infobar');
  clear(bar);
  bar.className = 'infobar hidden';
  if (status === 'dead') {
    bar.className = 'infobar err';
    const why = core && core.error ? core.error : 'The core process stopped.';
    bar.append(h('span.msgicon.err', { style: { width: '18px', height: '18px', fontSize: '8px' } }, '!'),
      h('span.msg', `Connor core is not running: ${why}`),
      ...(bridge && bridge.restartCore ? [h('button.small', { onclick: () => { bridge.restartCore(); } }, bridge.attach ? 'Reconnect' : 'Restart core')] : []),
      h('button.small', { onclick: () => switchTab('log') }, 'Show log'));
    if (core && core.tail && core.tail.length) {
      for (const line of core.tail) conn.inject('log', { level: 'error', source: 'core.console', text: line, ts: Date.now() / 1000 });
    }
    return;
  }
  const errs = store.serviceErrors || {};
  const names = Object.keys(errs);
  if (status === 'open' && names.length && !serviceErrorsDismissed) {
    bar.className = 'infobar';
    bar.append(h('span.msgicon.warn', { style: { width: '18px', height: '18px', fontSize: '8px' } }, '!'),
      h('span.msg', `${names.length} service${names.length > 1 ? 's' : ''} failed to start: ${names.join(', ')}. Hover for details.`),
      h('button.small', { onclick: () => switchTab('advanced') }, 'Details'),
      h('button.small', { onclick: () => { serviceErrorsDismissed = true; renderInfobar(conn.status, conn.coreInfo); } }, 'Dismiss'));
    bar.title = names.map(n => `${n}: ${errs[n]}`).join('\n');
  }
}

// ------------------------------------------------------------------ notifications
function initNotify() {
  conn.on('notify', d => {
    toast(d.text || '', d.level === 'error' ? 'err' : d.level || 'info', d.title || 'Connor');
  });
  // Connor kept a fact on its own (core: tools/info/memory.py, agent/memory_review.py): say so, with Undo
  conn.on('memory.saved', d => {
    if (!d || !d.fact) return;
    toast(`${d.updated ? 'Updated' : 'Remembered'}: ${d.fact}`, 'info', 'Memory', {
      label: 'Undo',
      run: () => conn.request('memory.undo', { id: d.id })
        .then(r => { if (r && r.ok === false) toast(r.error || 'Could not undo that.', 'warn', 'Memory'); })
        .catch(e => toast(`Could not undo: ${e.message}`, 'warn', 'Memory')),
    });
  });
  store.watch('serviceErrors', () => renderInfobar(conn.status, conn.coreInfo));
}

// A capture was deleted (the VR tab, or any client): every picture of it on screen becomes "Image deleted".
conn.on('vr.capture.deleted', d => markGone(d && d.ids));

// ------------------------------------------------------------------ boot
applyCachedTheme('desktop');           // settings can be seconds away while the core starts
store.watch('settings', s => applyTheme(s.ui && s.ui.theme, 'desktop', true));
initTitlebar();
initTabs();
startUserModules({ conn, store, toast });   // user modules' ui.js, loaded from the core
initStatusbar();
initNotify();
const bootTab = params.get('tab') || (bridge && bridge.dev && bridge.dev.tab) || 'chat';
switchTab(bootTab);
if (bridge && bridge.onAppCommand) {
  bridge.onAppCommand(cmd => {
    if (cmd && cmd.action === 'tab') switchTab(cmd.tab);
  });
}
conn.start();
if (params.get('demo') || (bridge && bridge.dev && bridge.dev.demo)) {
  import('./demo.js').then(m => m.runDemo(ctx)).catch(e => console.error('demo failed', e));
}
