// Tiny safe DOM builder. Strings always become text nodes; nothing is parsed as HTML.
//   h('div.card#x', {onclick, title, dataset:{a:1}, style:{...}}, 'text', child, [more])

const SVG_NS = 'http://www.w3.org/2000/svg';
const SVG_TAGS = new Set(['svg', 'path', 'polyline', 'polygon', 'rect', 'line', 'circle', 'g', 'text']);

function parseTag(spec) {
  const m = /^([a-zA-Z0-9-]+)?((?:[.#][\w-]+)*)$/.exec(spec) || [];
  const tag = m[1] || 'div';
  const classes = [];
  let id = null;
  for (const part of (m[2] || '').match(/[.#][\w-]+/g) || []) {
    if (part[0] === '.') classes.push(part.slice(1)); else id = part.slice(1);
  }
  return { tag, classes, id };
}

export function h(spec, attrs, ...children) {
  const { tag, classes, id } = parseTag(spec);
  const el = SVG_TAGS.has(tag) ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  if (classes.length) el.setAttribute('class', classes.join(' '));
  if (id) el.id = id;
  if (attrs && (typeof attrs !== 'object' || attrs instanceof Node || Array.isArray(attrs))) {
    children.unshift(attrs);
    attrs = null;
  }
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (k === 'class' || k === 'className') el.setAttribute('class', [el.getAttribute('class'), v].filter(Boolean).join(' '));
      else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k === 'text') el.textContent = String(v);
      else if (k in el && !SVG_TAGS.has(tag) && typeof v !== 'string') el[k] = v;
      else if (k === 'value' || k === 'checked' || k === 'disabled' || k === 'selected') el[k] = v;
      else el.setAttribute(k, v === true ? '' : String(v));
    }
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

export function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); return el; }

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/** 'ctrl+shift+f12' -> 'Ctrl + Shift + F12' */
export function prettyCombo(c) {
  if (!c) return '(none)';
  return String(c).split('+').map(k => (k.length <= 1 ? k.toUpperCase() : k[0].toUpperCase() + k.slice(1))).join(' + ');
}

export function fmtTime(ts) {
  const d = ts ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date();
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function fmtDateTime(ts) {
  if (!ts) return '';
  if (typeof ts === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(ts)) {   // date only: no timezone shift
    const d = new Date(`${ts}T12:00:00`);
    return isNaN(d) ? ts : d.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
  }
  const d = typeof ts === 'string' ? new Date(ts) : new Date(ts > 1e12 ? ts : ts * 1000);
  if (isNaN(d)) return String(ts);
  return d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

/** Only http(s) links are ever followed. */
export function safeUrl(u) {
  try {
    const url = new URL(String(u), location.href);
    return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
  } catch { return null; }
}

/** Image sources may also be data: / blob: (generated QR codes etc.). */
export function safeImg(u) {
  if (!u) return null;
  const s = String(u);
  if (/^data:image\/(png|jpeg|gif|webp|svg\+xml);/i.test(s) || s.startsWith('blob:')) return s;
  return safeUrl(s);
}

export function openExternal(url) {
  const u = safeUrl(url);
  if (!u) return;
  if (window.connor && window.connor.openExternal) window.connor.openExternal(u);
  else window.open(u, '_blank', 'noopener');
}

/** <a> that opens in the system browser. */
export function extLink(url, label) {
  const u = safeUrl(url);
  if (!u) return h('span', label || String(url || ''));
  return h('a', { href: u, title: u, onclick: e => { e.preventDefault(); openExternal(u); } }, label || u);
}

export function hostOf(url) {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return ''; }
}
