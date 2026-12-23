// VR panel page (offscreen, role=vrpanel). Laser input arrives as real mouse events
// (Electron main forwards `vr.panel.input` via webContents.sendInputEvent).
import { Connection } from '../renderer/ws.js';
import { renderCard, isDuplicateCard, useCoarseClocks, clocksInView, followClocks } from '../renderer/cards.js';
import { h, clear } from '../renderer/dom.js';
import { markGone } from '../renderer/capgone.js';
import { talkController, talkLabel, talkMode } from '../renderer/talk.js';
import { moduleDefs, syncUserModules } from '../renderer/modules/index.js';   // registers module card renderers
import { softWords } from '../renderer/confirm_words.js';
import { applyCachedTheme, applyTheme } from '../renderer/theme.js';

applyCachedTheme('vr');
const $ = id => document.getElementById(id);
const conn = new Connection({ role: 'vrpanel' });
useCoarseClocks();                 // a countdown here costs a 5.2 MB frame per change: see clocks.js
followClocks(conn);                // timers ending, stopwatches changing, and catching up on reconnect
// In seconds while the wrist panel is in view, coarse otherwise. The core says so in `vr.status`
// (`panel_in_view`, published at once on a change) and in the state `hello` carries.
const viewFrom = vr => clocksInView(!!(vr && vr.connected && vr.panel_in_view));
conn.on('vr.status', viewFrom);

// module panel hooks: defineModule({panel(conn, {$, h})}) - e.g. extra overlays on the panel
for (const d of moduleDefs()) {
  if (d.panel) { try { d.panel(conn, { $, h }); } catch (e) { console.error(`panel hook ${d.id} failed`, e); } }
}
const MAX_CARDS = 6;
const MODES = ['wrist', 'follow', 'world'];

let settings = null;
let state = {};
let currentTurn = null;
let answer = '';
let partialTimer = null;

// ------------------------------------------------------------------ header
function setLamps(s) {
  for (const k of ['listening', 'thinking', 'speaking']) $(`l-${k}`).classList.toggle('on', !!s[k]);
  // voice activation: amber while waiting for the wake word
  $('l-listening').classList.toggle('warn', !s.listening && s.wake === 'waiting');
  renderTalk();
}

/** Talk button reflects the talk mode; continuous shows a latched LISTENING state + hearing lamp. */
function renderTalk() {
  const s = state || {};
  const { label, hint, latched } = talkLabel(settings, s);
  const b = $('b-talk');
  $('talklabel').textContent = label;
  $('talkhint').textContent = hint;
  b.classList.toggle('latched', latched);
  b.classList.toggle('on', !!s.listening || latched || (holding && talkMode(settings) === 'hold'));
  const lamp = $('talkhear');
  lamp.classList.toggle('hidden', !(latched || s.listening));
  lamp.classList.toggle('on', !!s.hearing);
}
function tickClock() {
  const text = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if ($('vclock').textContent !== text) $('vclock').textContent = text;   // the same time written again is a whole frame
}
tickClock();
setInterval(tickClock, 15_000);

function applySettings(s) {
  settings = s;
  applyTheme(s.ui && s.ui.theme, 'vr', true);     // only a real change repaints: one frame, no more
  const name = (s.general && s.general.assistant_name) || 'Connor';
  $('vname').textContent = name;
  $('botname').textContent = name;
  const mode = (s.vr && s.vr.panel_mode) || 'wrist';
  $('modelabel').textContent = mode;
  renderTalk();
}

// ------------------------------------------------------------------ exchange
function showExchange() {
  $('idle').classList.add('hidden');
}

function setUser(text) {
  showExchange();
  $('you').classList.remove('hidden');
  $('utt').textContent = text;
  $('bot').classList.add('hidden');
  clear($('tools'));
  $('ans').textContent = '';
  answer = '';
}

function botEl() {
  showExchange();
  $('bot').classList.remove('hidden');
  return $('bot');
}

conn.on('chat.user', d => {
  currentTurn = d.turn_id;
  setUser(d.text || '');
  hidePartial();
});

conn.on('chat.delta', d => {
  if (d.turn_id !== currentTurn) { currentTurn = d.turn_id; answer = ''; }
  botEl();
  answer += d.text || '';
  $('ans').textContent = answer;
});

conn.on('chat.done', d => {
  if (d.turn_id !== currentTurn) return;
  botEl();
  if (d.text) { answer = d.text; $('ans').textContent = answer; }
});

conn.on('chat.error', d => {
  botEl();
  $('ans').textContent = `Something went wrong: ${d.error || 'error'}`;
});

// a message deleted in the chat leaves the panel too: the exchange it shows and the cards of its turn
conn.on('chat.deleted', d => {
  for (const t of d.turns || []) {
    if (t.turn_id === currentTurn) {
      if (t.user) { $('you').classList.add('hidden'); $('utt').textContent = ''; }
      if (t.reply) { $('bot').classList.add('hidden'); clear($('tools')); $('ans').textContent = ''; answer = ''; }
    }
    for (const el of [...$('cards').children]) if (el.dataset.turn === t.turn_id && t.reply) el.remove();
  }
});

const toolLines = new Map();
conn.on('chat.tool', d => {
  if (d.turn_id !== currentTurn) return;
  botEl();
  const st = d.status || 'running';
  const el = h('div.vtool',
    h(`span.badge${st === 'error' ? '.bad' : st === 'running' ? '.warn' : ''}`, h('b', 'tool'), h('i', st === 'running' ? 'run' : st === 'done' ? 'ok' : 'err')),
    h('span', d.name || ''), d.summary ? h('span', `– ${d.summary.length > 140 ? `${d.summary.slice(0, 140)}…` : d.summary}`) : null);
  const prev = toolLines.get(d.tool_id);
  if (prev && prev.isConnected) prev.replaceWith(el); else $('tools').append(el);
  toolLines.set(d.tool_id, el);
  while ($('tools').children.length > 3) $('tools').firstChild.remove();
});

function hidePartial() { $('partial').classList.add('hidden'); $('ptext').textContent = ''; }
conn.on('stt.partial', d => {
  showExchange();
  clearTimeout(partialTimer);
  $('partial').classList.remove('hidden');
  $('ptext').textContent = d.text || '';
});
conn.on('stt.final', d => {
  $('ptext').textContent = d.text || '';
  clearTimeout(partialTimer);
  partialTimer = setTimeout(hidePartial, 1500);
});

// ------------------------------------------------------------------ cards
conn.on('card', d => {
  const host = $('cards');
  if (isDuplicateCard(d, host)) return;      // regenerated draft: the existing card updates itself
  const el = renderCard(d, { conn, vr: true });
  if (d.turn_id) el.dataset.turn = d.turn_id;      // so deleting that turn's reply can take it down
  host.prepend(el);
  while (host.children.length > MAX_CARDS) host.lastChild.remove();
  host.scrollTop = 0;
});
conn.on('vr.capture.deleted', d => markGone(d && d.ids));      // a deleted capture's card says "Image deleted"

// ------------------------------------------------------------------ confirmation
let confirmTimer = null;
let activeConfirm = null;
conn.on('confirm.request', d => {
  const box = $('confirm');
  clear(box);
  clearInterval(confirmTimer);
  activeConfirm = d.confirm_id;
  const timeout = Number(d.timeout) || 90;
  const soft = !!d.auto_approve;          // goes ahead by itself unless interrupted
  const w = softWords(d.kind);
  const started = Date.now();
  const bar = h('div', { style: { width: '100%', height: '100%' } });
  const label = rem => soft ? (rem > 0 ? `${w.going} in ${Math.ceil(rem)} s – say “stop” to cancel` : `${w.going}…`)
    : `${Math.ceil(rem)} s – or say “yes” / “no”`;
  const left = h('div.left', label(timeout));
  const answerIt = (approved, choice) => {
    conn.request('confirm.respond', { confirm_id: d.confirm_id, approved, ...(choice ? { choice } : {}) }).catch(() => {});
    hideConfirm(d.confirm_id);
  };
  box.append(h('div.dialog',
    h('div.caption', soft ? w.caption : 'Confirm'),
    h('div.body',
      h('div.row', { style: { alignItems: 'flex-start', gap: '22px' } },
        h('div.msgicon.warn', soft ? '»' : '?'),
        h('div.grow', h('div.ctitle', d.title || 'Allow this?'), d.detail ? h('div.cdetail', d.detail) : null)),
      h('div.meter', bar), left,
      h('div.cbtns',
        h('button.yes', { onclick: () => answerIt(true) }, soft ? w.now : 'Yes'),
        d.extra && d.extra.id ? h('button.extra', { onclick: () => answerIt(true, d.extra.id) }, String(d.extra.label || d.extra.id)) : null,
        h('button.no', { onclick: () => answerIt(false) }, soft ? 'Cancel' : 'No')))));
  box.classList.remove('hidden');
  confirmTimer = setInterval(() => {
    const rem = Math.max(0, timeout - (Date.now() - started) / 1000);
    bar.style.width = `${(rem / timeout) * 100}%`;
    left.textContent = label(rem);
    if (rem <= 0 && !soft) hideConfirm(d.confirm_id);   // soft: wait for confirm.resolved
  }, soft ? 250 : 1000);
});
function hideConfirm(id) {
  if (id && id !== activeConfirm) return;
  clearInterval(confirmTimer);
  activeConfirm = null;
  $('confirm').classList.add('hidden');
  clear($('confirm'));
}
conn.on('confirm.resolved', d => hideConfirm(d.confirm_id));

// ------------------------------------------------------------------ toasts
conn.on('notify', d => {
  const host = $('vtoasts');
  const lvl = d.level || 'info';
  const el = h(`div.vtoast.${lvl}`,
    h(`div.msgicon${lvl === 'error' ? '.err' : lvl === 'info' ? '' : '.warn'}`, lvl === 'info' ? 'i' : '!'),
    h('div.grow', h('div.tt', d.title || 'Connor'), d.text ? h('div', d.text) : null));
  host.append(el);
  while (host.children.length > 2) host.firstChild.remove();
  setTimeout(() => el.remove(), lvl === 'alarm' ? 15000 : 6000);
});

conn.on('vr.shutter', d => {
  const host = $('vtoasts');
  const msg = d && d.auto_ask ? 'Captured. Ask about it now, or wait for the default question.'
    : 'Captured. Ask Connor about it ("what is this?").';
  const el = h('div.vtoast', h('div.msgicon', '*'), h('div.grow', h('div.tt', 'Snap!'), h('div', msg)));
  host.append(el);
  while (host.children.length > 2) host.firstChild.remove();
  setTimeout(() => el.remove(), 3500);
});

// (the subtitle strip #subs / #sorig / #strans is driven by modules' panel hooks, e.g. live_translation)

// ------------------------------------------------------------------ buttons
const talk = $('b-talk');
const talkCtl = talkController(conn, () => settings);
let holding = false;
talk.addEventListener('mousedown', e => {
  if (e.button !== 0) return;
  holding = true;
  if (talkMode(settings) === 'hold') talk.classList.add('on');
  talkCtl.press();
});
const release = () => { if (holding) { holding = false; talkCtl.release(); renderTalk(); } };
talk.addEventListener('mouseup', release);
talk.addEventListener('mouseleave', release);
$('b-stop').addEventListener('click', () => { conn.send('tts.stop'); conn.send('chat.cancel'); });
$('b-mode').addEventListener('click', () => {
  const cur = (settings && settings.vr && settings.vr.panel_mode) || 'wrist';
  const next = MODES[(MODES.indexOf(cur) + 1) % MODES.length];
  $('modelabel').textContent = next;
  conn.request('vr.panel.mode', { mode: next }).catch(() => {
    conn.request('settings.update', { patch: { vr: { panel_mode: next } } }).catch(() => {});
  });
});
$('b-center').addEventListener('click', () => conn.send('vr.recenter'));

// ------------------------------------------------------------------ connection
// user modules' ui.js (card renderers for the panel too)
const userModules = mods => syncUserModules(mods, { conn, store: null, toast: null });
conn.on('modules.changed', d => d && Array.isArray(d.modules) && userModules(d.modules));
conn.on('hello', d => {
  if (d && Array.isArray(d.modules)) userModules(d.modules);
  if (d.settings) applySettings(d.settings);
  if (d.state) { state = d.state; setLamps(state); viewFrom(d.state.vr); }
});
conn.on('settings', d => d.settings && applySettings(d.settings));
conn.on('state', d => { state = d; setLamps(d); });
conn.onStatus(({ status }) => {
  const el = $('conn');
  if (status === 'open' || conn.mocks.size) { el.classList.add('hidden'); return; }
  viewFrom(null);                   // nobody is telling the page now: coarse until the core says so again
  el.classList.remove('hidden');
  el.textContent = status === 'dead' ? 'Connor core stopped. Check the desktop window.' : 'Connecting to Connor…';
});

conn.start();
if (new URLSearchParams(location.search).get('demo')) {
  window.__demoTheme = theme => applyTheme(theme, 'vr');      // main's checks: does the panel take a theme?
  window.__demoView = on => conn.inject('vr.status', { connected: true, panel_in_view: !!on });   // ... and its clocks, in view or not
  window.__demoHello = on => conn.inject('hello', { client_id: 'demo', state: { ...state, vr: { connected: true, panel_in_view: !!on } }, settings });   // a page that came late
  window.__demoQuiet = () => conn.inject('confirm.resolved', { confirm_id: 'k1' });    // its countdown paints every second: not what is measured
  window.__demoClockTick = tickClock;                          // ... and is the header's clock written only on a change?
  window.__demoClocks = () => Array.from(document.querySelectorAll('.countup[data-since], .countdown[data-due]'), el => el.textContent);
  import('../renderer/demo.js').then(m => { m.runPanelDemo(conn); $('conn').classList.add('hidden'); });
}
