// Desktop overlay page. Electron main sends {type: show|hide|clear|clear-cards|layout|modules|theme|
// caption|caption-hide|clock} over IPC; this page only draws and animates (transform and opacity, nothing
// else). With no card and no caption on it the page runs no timer or animation, and main hides the
// window.
import { renderCard, applyClockEvent } from '../renderer/cards.js';
import { h, clear } from '../renderer/dom.js';
import { syncUserModules } from '../renderer/modules/index.js';
import { applyTheme } from '../renderer/theme.js';
import { captionController } from './caption.js';

const stage = document.getElementById('stage');
const capHost = document.getElementById('caption');
const bridge = window.connor && window.connor.overlay;
const OUT_MS = 420;       // fallback for a retract whose transitionend never comes
const CAP_GAP = 3;        // px at size 1, between a card and the caption under it
const params = new URLSearchParams(location.search);
let size = 1;

function layout(m) {
  const root = document.documentElement.style;
  size = m.scale || 1;
  root.setProperty('--s', String(size));
  root.setProperty('--op', String(m.opacity || 1));
  stage.dataset.pos = capHost.dataset.pos = m.position || 'top_center';
  placeCaption();
}

function idleCheck() {
  if (!stage.querySelector('.island') && !caption.busy && bridge) bridge.idle();
}

const caption = captionController(capHost, idleCheck);

/** The caption hangs from the top edge, or under the card that does. */
function placeCaption() {
  if (!caption.busy) return;
  const card = stage.querySelector('.island:not(.out)');
  caption.place(card ? card.offsetHeight + Math.round(CAP_GAP * size) : 0);
}

function retract(el) {
  if (el.classList.contains('out')) return;
  el.classList.remove('in');
  el.classList.add('out');
  let gone = false;
  const done = () => {
    if (gone) return;
    gone = true;
    if (el._resize) el._resize.disconnect();
    el.remove();
    idleCheck();
  };
  el.addEventListener('transitionend', e => { if (e.target === el && e.propertyName === 'transform') done(); });
  setTimeout(done, OUT_MS);
}

/** A newer card replaces the one showing: the old one goes up as the new one comes down. */
function show(m) {
  for (const old of stage.querySelectorAll('.island:not(.out)')) retract(old);
  const el = h('div.island', renderCard(m.card, { compact: true }));
  for (const img of el.querySelectorAll('img')) img.loading = 'eager';
  stage.append(el);
  el.getBoundingClientRect();           // commit the start position so the drop animates
  el.classList.add('in');
  el._resize = new ResizeObserver(placeCaption);     // a late image changes the card's height
  el._resize.observe(el);
}

function showCaption(m) {
  caption.show(m);
  placeCaption();
}

function hideCards() {
  stage.querySelectorAll('.island').forEach(retract);
  placeCaption();
  idleCheck();
}

function dropCards() {
  for (const el of stage.querySelectorAll('.island')) if (el._resize) el._resize.disconnect();
  clear(stage);
  placeCaption();
}

if (bridge) {
  bridge.onMessage(m => {
    if (m.type === 'show') { show(m); placeCaption(); }
    else if (m.type === 'hide') hideCards();
    else if (m.type === 'clear') { dropCards(); caption.clear(); }
    else if (m.type === 'clear-cards') { dropCards(); idleCheck(); }
    else if (m.type === 'layout') layout(m);
    else if (m.type === 'theme') applyTheme(m.theme);
    else if (m.type === 'caption') showCaption(m);
    else if (m.type === 'caption-hide') caption.hide();
    else if (m.type === 'clock') applyClockEvent(m.event, m.data);
    else if (m.type === 'modules') {
      syncUserModules(m.modules, { conn: { port: m.port, token: m.token, request: () => Promise.reject(new Error('not connected')), on: () => () => {} }, store: null, toast: null });
    }
  });
  bridge.ready();
}

// dev screenshots (--overlay-shots): show a card right away, without the bridge
window.__demoTheme = theme => applyTheme(theme);
window.__demoShow = (card, position = 'top_center', scale = 1, opacity = 1) => {
  layout({ position, scale, opacity });
  document.body.classList.toggle('backdrop', params.has('backdrop'));
  show({ card });
  placeCaption();
};
window.__demoCaption = (text, state, position = 'top_center', scale = 1, opacity = 1, reply = '', page = '') => {
  layout({ position, scale, opacity });
  document.body.classList.toggle('backdrop', params.has('backdrop'));
  showCaption({ text, state, reply, page });
};
window.__demoClear = () => { dropCards(); caption.clear(); };
