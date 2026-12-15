// Shared card renderer (desktop chat + VR panel). See docs/protocol.md "Cards".
// Every string from the core is inserted as text; links go through openExternal.
//
//   import { renderCard } from '../renderer/cards.js';
//   el.append(renderCard({card_id, kind, data}, {onAskCapture, conn, vr}))
//
// opts.conn (a Connection) enables interactive cards (discord_draft buttons + live status);
// opts.vr hides keyboard-only controls and uses the panel's big buttons;
// opts.compact = shown somewhere nothing can be clicked (desktop overlay, card PNGs): no conn, no
// live behaviour, and their CSS hides the controls;
// opts.imageActions adds Copy image / Save PNG to the caption (desktop chat; needs the Electron
// bridge, which draws the picture only when one is pressed).

import { h, clear, extLink, hostOf, safeImg, safeUrl, openExternal, fmtTime } from './dom.js';
import { exactText, tenthsText, coarseDown, coarseUp, nextCoarseTick } from './clocks.js';
import { captureIdOfUrl, isGone, goneNote } from './capgone.js';

const KIND_LABEL = {
  text: 'note', images: 'images', weather: 'weather', fact_check: 'fact check',
  sources: 'sources', qr: 'qr', capture: 'capture', ocr: 'ocr', translation: 'translate',
  timer: 'timer', stopwatch: 'stopwatch', list: 'list', system: 'system', confirm_result: 'confirm',
};

/**
 * @param {{card_id?:string, kind:string, data:object}} card
 * @param {{onAskCapture?:(id:string)=>void, conn?:object, vr?:boolean, compact?:boolean, imageActions?:boolean}} [opts]
 */
export function renderCard(card, opts = {}) {
  const kind = String(card && card.kind || 'text');
  const data = (card && card.data) || {};
  const r = RENDERERS[kind] || renderUnknown;
  let title, body, dataset;
  try {
    ({ title, body, dataset } = r(data, opts));
  } catch (e) {
    title = `Card (${kind})`;
    body = h('p.sub', `Could not render this card: ${e && e.message}`);
  }
  const label = data.kind && kind === 'timer' ? data.kind : (KIND_LABEL[kind] || kind);
  const cap = h('span.ttl', title || '');
  const acts = opts.imageActions ? imageActions(kind, data) : null;
  const el = h('div.card', { dataset: { kind, cardId: card && card.card_id || '', ...(dataset || {}) } },
    h('div.card-cap', cap, acts, h('span.kind', label)),
    h('div.card-body', body));
  if (body && body._bindCard) body._bindCard(el, cap);
  return el;
}

/** Copy image / Save PNG. The card goes to Electron, which draws it offscreen only now. */
function imageActions(kind, data) {
  const api = window.connor && window.connor.cards;
  if (!api) return null;
  const act = (label, title, run, doneText) => {
    const b = h('button.cardact', { title, onclick: async e => {
      e.stopPropagation();
      b.disabled = true;
      b.textContent = 'Drawing';
      let r;
      try { r = await run({ kind, data: dataNow(kind, data) }); } catch (err) { r = { ok: false, error: String(err && err.message || err) }; }
      b.disabled = false;
      b.textContent = r.ok ? doneText : r.canceled ? label : 'Failed';
      b.title = r.ok || r.canceled ? title : `Could not make the picture: ${r.error || 'unknown error'}`;
      setTimeout(() => { b.textContent = label; b.title = title; }, 1600);
    } }, label);
    return b;
  };
  return h('span.card-acts',
    act('Copy image', 'Copy this card to the clipboard as a picture', api.copyImage, 'Copied'),
    act('Save PNG', 'Save this card as a PNG file', api.savePng, 'Saved'));
}

/**
 * Register a renderer for a card kind (modules do this from app/renderer/modules/<id>.js).
 *   render(data, opts) -> { title, body, dataset? }    (body: Node | Node[]; may set body._bindCard(el, cap))
 *   opts.label: short caption tag (pixel font, e.g. 'quote')
 *   opts.isDuplicate(card, root) -> bool: hosts skip a card that updates an existing one in place
 * Returns an unregister function.
 */
export function registerCard(kind, render, opts = {}) {
  const k = String(kind);
  RENDERERS[k] = render;
  if (opts.label) KIND_LABEL[k] = opts.label;
  if (opts.isDuplicate) DUPLICATE[k] = opts.isDuplicate;
  return () => {
    if (RENDERERS[k] === render) { delete RENDERERS[k]; delete KIND_LABEL[k]; delete DUPLICATE[k]; }
  };
}

const DUPLICATE = {};

/**
 * A card that updates an existing one in place (e.g. a regenerated draft re-emits a card with
 * the same id) is skipped by the hosts. Kinds opt in via registerCard(..., {isDuplicate}).
 */
export function isDuplicateCard(card, root = document) {
  const fn = card && DUPLICATE[card.kind];
  if (!fn) return false;
  try { return !!fn(card, root); } catch { return false; }
}

// ------------------------------------------------------------------ helpers
const str = v => (v === null || v === undefined ? '' : String(v));
const num = v => (typeof v === 'number' && isFinite(v) ? v : (v !== null && v !== '' && isFinite(Number(v)) ? Number(v) : null));

function img(src, attrs = {}) {
  const s = safeImg(src);
  if (!s) return h('div.well.sub', 'image unavailable');
  const capId = attrs.captureId || captureIdOfUrl(s);        // a picture of a capture that was deleted: say so
  if (isGone(capId)) return goneNote();
  const el = h('img', { src: s, alt: attrs.alt || '', loading: 'lazy', class: attrs.class, referrerpolicy: 'no-referrer',
    'data-capture-id': attrs.captureId || null });
  el.addEventListener('error', () => {
    if (attrs.fallback && el.src !== attrs.fallback) { el.src = attrs.fallback; return; }
    el.replaceWith(capId ? goneNote() : h('div.well.sub', 'image unavailable'));    // a capture's file that is not there was deleted
  }, { once: false });
  return el;
}

function zoomable(src, title, extra = {}, captureId = '') {
  const el = img(src, { class: 'shot', alt: title, captureId });
  el.addEventListener('click', () => openLightbox(src, title, extra));
  return el;
}

function fmtMoney(v, currency, asset) {
  const n = num(v);
  if (n === null) return str(v);
  const digits = asset === 'fx' ? 4 : Math.abs(n) >= 1 ? 2 : 6;
  try {
    return new Intl.NumberFormat(undefined, { style: 'currency', currency: currency || 'USD',
      minimumFractionDigits: asset === 'fx' ? 4 : undefined, maximumFractionDigits: digits }).format(n);
  } catch {
    return `${n.toFixed(digits)} ${currency || ''}`.trim();
  }
}

function signed(n, digits = 2, suffix = '') {
  const v = num(n);
  if (v === null) return '';
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}${suffix}`;
}

function sparkline(values, up) {
  const pts = (values || []).map(num).filter(v => v !== null);
  if (pts.length < 2) return null;
  const min = Math.min(...pts), max = Math.max(...pts);
  const span = max - min || 1;
  const W = 200, H = 40, pad = 3;
  const coords = pts.map((v, i) => {
    const x = (i / (pts.length - 1)) * W;
    const y = pad + (1 - (v - min) / span) * (H - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const color = up ? 'var(--accent)' : 'var(--red)';
  const y0 = pad + (1 - (pts[0] - min) / span) * (H - pad * 2);
  const svg = h('svg', { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: 'none', class: 'spark' },
    h('line', { x1: 0, x2: W, y1: y0.toFixed(1), y2: y0.toFixed(1), style: { stroke: 'var(--hi)' }, 'stroke-width': 1,
      'stroke-dasharray': '2 3', 'vector-effect': 'non-scaling-stroke' }),
    h('polyline', { points: coords.join(' '), fill: 'none', style: { stroke: color }, 'stroke-width': 1.5,
      'vector-effect': 'non-scaling-stroke', 'stroke-linejoin': 'round' }));
  return svg;
}

function sourcesList(sources) {
  const list = (sources || []).filter(Boolean);
  if (!list.length) return null;
  return h('ol.srcs', list.map(s => {
    const url = typeof s === 'string' ? s : s.url;
    const title = (typeof s === 'object' && s.title) || hostOf(url) || url;
    return h('li', extLink(url, title), ' ', h('span.host', hostOf(url)));
  }));
}

// ------------------------------------------------------------------ pixel weather icons
const WX = {
  sun: ['.....Y.....', '.Y...Y...Y.', '..Y.....Y..', '....YYY....', '...YYYYY...', 'YY.YYYYY.YY',
        '...YYYYY...', '....YYY....', '..Y.....Y..', '.Y...Y...Y.', '.....Y.....'],
  partly: ['..Y........', 'Y.Y.Y......', '.YYY.......', 'YYYYYWWW...', '.YYYWWWWW..', '..WWWWWWWW.',
           '.WWWWWWWWWW', '.WWWWWWWWWW', '..WWWWWWWW.', '...........', '...........'],
  cloud: ['...........', '...........', '....WWW....', '...WWWWW...', '.WWWWWWWW..', 'WWWWWWWWWWW',
          'WWWWWWWWWWW', '.WWWWWWWWW.', '...........', '...........', '...........'],
  rain: ['....WWW....', '...WWWWW...', '.WWWWWWWW..', 'WWWWWWWWWWW', 'WWWWWWWWWWW', '.WWWWWWWWW.',
         '...........', '.B..B..B...', 'B..B..B....', '...........', '.B..B..B...'],
  snow: ['....WWW....', '...WWWWW...', '.WWWWWWWW..', 'WWWWWWWWWWW', 'WWWWWWWWWWW', '.WWWWWWWWW.',
         '...........', '.S...S...S.', '...S...S...', '.S...S...S.', '...........'],
  storm: ['....WWW....', '...WWWWW...', '.WWWWWWWW..', 'WWWWWWWWWWW', 'WWWWWWWWWWW', '.WWWWWWWWW.',
          '.....YY....', '....YY.....', '...YYYY....', '....YY.....', '...YY......'],
  fog: ['...........', '...........', 'WWWWWWWW...', '...........', '..WWWWWWWWW', '...........',
        'WWWWWWWWW..', '...........', '..WWWWWWWWW', '...........', '...........'],
  night: ['...........', '....MMM....', '..MMM......', '.MMM.......', '.MMM.......', '.MMM.......',
          '.MMMM......', '..MMMM...M.', '...MMMMMM..', '.....MM....', '...........'],
};
const WX_COLORS = { Y: '#c9ad5e', W: '#8a9f82', B: '#7fa9a0', S: '#d8ecce', M: '#b9c79a' };

function wxKey(desc, icon) {
  const s = `${str(desc)} ${str(icon)}`.toLowerCase();
  if (/thunder|storm|lightning/.test(s)) return 'storm';
  if (/snow|sleet|flurr|ice|hail/.test(s)) return 'snow';
  if (/rain|drizzle|shower/.test(s)) return 'rain';
  if (/fog|mist|haze|smoke/.test(s)) return 'fog';
  if (/partly|few|scattered|broken|mostly sunny/.test(s)) return 'partly';
  if (/cloud|overcast/.test(s)) return 'cloud';
  if (/night|moon/.test(s) || /[\u{1F311}-\u{1F31C}]/u.test(str(icon))) return 'night';
  return 'sun';
}

export function weatherIcon(desc, icon, cls = 'pxicon') {
  const map = WX[wxKey(desc, icon)];
  const svg = h('svg', { viewBox: '0 0 11 11', class: cls, 'shape-rendering': 'crispEdges' });
  map.forEach((row, y) => [...row].forEach((ch, x) => {
    if (WX_COLORS[ch]) svg.append(h('rect', { x, y, width: 1, height: 1, fill: WX_COLORS[ch] }));
  }));
  return svg;
}

// ------------------------------------------------------------------ renderers
const RENDERERS = {
  text(d) {
    return { title: str(d.title) || 'Note', body: str(d.body).split(/\n{2,}/).map(p => h('p', p)) };
  },

  images(d) {
    const imgs = (d.images || []).slice(0, 12);
    const gallery = h('div.gallery', imgs.map((im, i) => {
      const fig = h('figure', { title: str(im.title) },
        img(im.thumb || im.url, { alt: str(im.title), fallback: safeImg(im.url) }),
        h('figcaption', str(im.title) || hostOf(im.source || im.url)));
      fig.addEventListener('click', () => openGallery(imgs, i));
      return fig;
    }));
    return {
      title: d.query ? `Images: ${d.query}` : 'Images',
      body: imgs.length ? gallery : h('p.sub', 'No images found.'),
    };
  },

  weather(d) {
    const now = d.now || {};
    // icons from the core may be emoji; we only use them as hints for the pixel icon
    let deg = d.temp_unit || (d.units === 'metric' ? '°C' : d.units === 'imperial' ? '°F' : '°');
    if (/^[CF]$/i.test(deg)) deg = `°${deg.toUpperCase()}`;
    const t = v => (num(v) === null ? (v == null ? '–' : str(v)) : `${Math.round(num(v))}${deg}`);
    const wind = num(now.wind) !== null ? `${Math.round(num(now.wind))} ${d.wind_unit || ''}`.trim() : str(now.wind);
    const days = (d.days || []).slice(0, 7);
    const dayName = (s, i) => {
      if (/^\d{4}-\d{2}-\d{2}$/.test(String(s))) {
        if (i === 0) return 'Today';
        const dt = new Date(`${s}T12:00:00`);
        return isNaN(dt) ? str(s) : dt.toLocaleDateString([], { weekday: 'short' });
      }
      return str(s);
    };
    const sun = days[0] && (days[0].sunrise || days[0].sunset) ? `${str(days[0].sunrise) || '?'} / ${str(days[0].sunset) || '?'}` : null;
    const kv = (k, v) => (v === null || v === undefined || v === '' ? null : h('tr', h('td', k), h('td', v)));
    return {
      title: str(d.location) || 'Weather',
      body: [
        h('div.row', { style: { gap: '.8em', alignItems: 'flex-start' } },
          weatherIcon(now.desc, now.icon),
          h('div', h('div.big', t(now.temp)), h('div', str(now.desc))),
          h('table.kv.right', h('tbody',
            kv('Feels like', now.feels_like != null ? t(now.feels_like) : null),
            kv('Wind', wind || null),
            kv('Humidity', now.humidity != null ? (num(now.humidity) !== null ? `${Math.round(num(now.humidity))}%` : str(now.humidity)) : null),
            kv('Sunrise / set', sun)))),
        days.length ? h('table.days', h('tbody', days.map((day, i) => h('tr',
          h('td', { style: { whiteSpace: 'nowrap' } }, dayName(day.date, i)),
          h('td', { style: { width: '1.6em' } }, weatherIcon(day.desc, day.icon, 'pxicon-sm')),
          h('td', str(day.desc)),
          h('td.sub', { style: { textAlign: 'right', whiteSpace: 'nowrap' } }, num(day.precip_pct) !== null ? `${Math.round(num(day.precip_pct))}% rain` : ''),
          h('td', { style: { textAlign: 'right', whiteSpace: 'nowrap' } },
            `${t(day.hi)} / `, h('span.sub', t(day.lo))))))) : null,
      ],
    };
  },

  fact_check(d) {
    const v = ['true', 'false', 'mixed', 'unverified'].includes(d.verdict) ? d.verdict : 'unverified';
    return {
      title: 'Fact check',
      body: [
        h('div.row', { style: { alignItems: 'flex-start', gap: '.8em' } },
          h(`span.verdict.v-${v}`, v.toUpperCase()),
          h('div.grow', h('div.sub', 'Claim'), h('div', { style: { fontStyle: 'italic' } }, `“${str(d.claim)}”`))),
        d.summary && h('p', { style: { marginTop: '.6em' } }, str(d.summary)),
        sourcesList(d.sources),
      ],
    };
  },

  sources(d) {
    return { title: 'Sources', body: sourcesList(d.sources) || h('p.sub', 'No sources.') };
  },

  qr(d) {
    const isUrl = d.is_url && safeUrl(d.text);
    return {
      title: d.mode === 'read' ? 'QR code read' : 'QR code',
      body: h('div.row', { style: { alignItems: 'flex-start', gap: '1em' } },
        d.image_url ? (() => { const i = img(d.image_url, { class: 'qr', alt: 'QR code' }); i.addEventListener('click', () => openLightbox(d.image_url, 'QR code')); return i; })() : null,
        h('div.grow',
          h('div.sub', d.mode === 'read' ? 'Contents' : 'Encodes'),
          h('div.well', { style: { wordBreak: 'break-all' } }, isUrl ? extLink(d.text, str(d.text)) : str(d.text)))),
    };
  },

  capture(d, opts) {
    return {
      title: 'Capture',
      body: [
        zoomable(d.url, d.prompt || 'Capture', {}, d.capture_id),
        d.prompt && h('p', { style: { marginTop: '.5em' } }, h('span.sub', 'Prompt: '), str(d.prompt)),
        opts.onAskCapture && d.capture_id && !isGone(d.capture_id) && h('div.row', { style: { marginTop: '.4em' }, 'data-capture-ask': d.capture_id },
          h('button.small', { onclick: () => opts.onAskCapture(d.capture_id, d.url) }, 'Ask about this…')),
      ],
    };
  },

  ocr(d) {
    const pre = h('pre.well', str(d.text));
    return {
      title: 'Text recognized',
      body: [
        h('button.small.copy', { onclick: e => copyText(d.text, e.currentTarget) }, 'Copy'),
        d.image_url && h('div', { style: { marginBottom: '.5em' } }, zoomable(d.image_url, 'OCR source')),
        pre,
      ],
    };
  },

  translation(d) {
    return {
      title: `Translation ${str(d.source_lang).toUpperCase()} → ${str(d.target_lang).toUpperCase()}`,
      body: [
        h('div.sub', str(d.source_lang) || 'Original'),
        h('div.well', str(d.original)),
        h('div.sub', { style: { marginTop: '.5em' } }, str(d.target_lang) || 'Translation'),
        h('div', { style: { fontSize: '1.4em', color: 'var(--text-hi)' } }, str(d.translated)),
        d.romanized && h('div.sub', { style: { fontStyle: 'italic', marginTop: '.2em' } }, str(d.romanized)),
      ],
    };
  },

  timer(d) {
    const due = num(d.due_ts);
    const dueMs = due === null ? null : toMs(due);
    const kind = d.kind || 'timer';
    const end = d.status ? d : timerEnds.get(str(d.timer_id));    // the chat log's copy, or the page heard it
    const cd = end ? h('span.countdown') : countdown(d.due_ts);
    cd.style.display = 'block';
    const sub = dueMs !== null ? h('div.sub', `${kind === 'timer' ? 'Ends' : 'Due'} ${new Date(dueMs).toLocaleString([], {
      weekday: 'short', hour: '2-digit', minute: '2-digit', second: kind === 'timer' ? '2-digit' : undefined })}`) : null;
    if (sub) cd._sub = sub;
    if (end) showTimerEnd(cd, end.status, endMs(end, dueMs));
    return {
      title: str(d.label) || kind[0].toUpperCase() + kind.slice(1),
      body: [cd, sub],
      dataset: d.timer_id !== undefined && d.timer_id !== null ? { timerId: str(d.timer_id) } : {},
    };
  },

  stopwatch(d, opts) {
    const latest = stopwatchNow.get(str(d.stopwatch_id));
    const box = h('div.sw');
    box._fill = s => fillStopwatch(box, s, opts);
    box._fill(latest && (num(latest.updated_ts) || 0) >= (num(d.updated_ts) || 0) ? latest : d);
    return {
      title: str(d.label) || 'Stopwatch',
      body: box,
      dataset: d.stopwatch_id !== undefined && d.stopwatch_id !== null ? { stopwatchId: str(d.stopwatch_id) } : {},
    };
  },

  list(d) {
    const items = d.items || [];
    return {
      title: str(d.title) || 'List',
      body: items.length ? h('ul.items', items.map(i => h('li', typeof i === 'object' ? str(i.text || i.title || JSON.stringify(i)) : str(i))))
                         : h('p.sub', '(empty)'),
    };
  },

  system(d) {
    const bar = (label, pct, extra) => {
      const p = num(pct);
      if (p === null) return null;
      const lvl = p >= 90 ? 'err' : p >= 75 ? 'warn' : '';
      return h('tr', h('td', { style: { whiteSpace: 'nowrap' } }, label),
        h('td', { style: { width: '45%' } }, h(`div.meter${lvl ? '.' + lvl : ''}`, h('div', { style: { width: `${Math.max(0, Math.min(100, p))}%` } }))),
        h('td', { style: { whiteSpace: 'nowrap' } }, `${Math.round(p)}%`, extra ? h('span.sub', ` · ${extra}`) : null));
    };
    const gbFromMb = v => (num(v) === null ? '?' : `${(num(v) / 1024).toFixed(1)} GB`);
    const gbs = v => (num(v) === null ? '?' : `${num(v).toFixed(1)} GB`);
    const gpus = Array.isArray(d.gpus) && d.gpus.length ? d.gpus : (d.gpu ? [d.gpu] : []);
    const ramUsed = d.ram_used_gb ?? d.ram_used, ramTotal = d.ram_total_gb ?? d.ram_total;
    const rows = [
      bar('CPU', d.cpu_pct, [d.cpu_count && `${d.cpu_count} threads`, d.cpu_mhz && `${d.cpu_mhz} MHz`].filter(Boolean).join(' · ')),
      bar('RAM', d.ram_pct, ramUsed !== undefined ? `${gbs(ramUsed)} / ${gbs(ramTotal)}` : ''),
    ];
    gpus.forEach((g, i) => {
      const tag = gpus.length > 1 ? ` ${i}` : '';
      rows.push(bar(`GPU${tag}`, g.util, [num(g.temp) !== null && `${Math.round(g.temp)}°C`, num(g.power_w) !== null && `${g.power_w} W`].filter(Boolean).join(' · ')));
      if (num(g.vram_total)) rows.push(bar(`VRAM${tag}`, (num(g.vram_used) / num(g.vram_total)) * 100, `${gbFromMb(g.vram_used)} / ${gbFromMb(g.vram_total)}`));
    });
    for (const dk of (d.disks || []).slice(0, 6)) {
      rows.push(bar(`Disk ${str(dk.mount)}`, dk.used_pct, `${gbs(dk.free_gb)} free of ${gbs(dk.total_gb)}`));
    }
    const procTable = (title, list, fmt) => (list && list.length ? h('div.grow',
      h('div.sub', title),
      h('table.kv', h('tbody', list.slice(0, 5).map(p => h('tr',
        h('td', { style: { color: 'var(--text)' } }, `${str(p.name)}${p.count > 1 ? ` ×${p.count}` : ''}`),
        h('td', { style: { textAlign: 'right', whiteSpace: 'nowrap' } }, fmt(p))))))) : null);
    const procs = [
      procTable('Top CPU', d.top_cpu, p => `${num(p.cpu_pct) !== null ? num(p.cpu_pct).toFixed(1) : '?'}%`),
      procTable('Top memory', d.top_ram, p => (num(p.ram_mb) >= 1024 ? `${(p.ram_mb / 1024).toFixed(1)} GB` : `${p.ram_mb} MB`)),
    ].filter(Boolean);
    const known = new Set(['cpu_pct', 'cpu_count', 'cpu_mhz', 'ram_pct', 'gpu', 'gpus', 'ram_used', 'ram_total', 'ram_used_gb',
      'ram_total_gb', 'disks', 'top_cpu', 'top_ram', 'uptime_s']);
    const extra = Object.entries(d).filter(([k, v]) => !known.has(k) && v !== null && v !== undefined);
    const up = num(d.uptime_s);
    const upText = up === null ? null : `up ${Math.floor(up / 86400) ? `${Math.floor(up / 86400)}d ` : ''}${Math.floor((up % 86400) / 3600)}h ${Math.floor((up % 3600) / 60)}m`;
    return {
      title: ['System', gpus[0] && gpus[0].name, upText].filter(Boolean).join(' · '),
      body: [
        h('table.bars', { style: { width: '100%' } }, h('tbody', rows)),
        procs.length ? h('div.row', { style: { alignItems: 'flex-start', gap: '1.5em', marginTop: '.6em' } }, procs) : null,
        extra.length ? h('table.kv', { style: { marginTop: '.5em' } }, h('tbody', extra.map(([k, v]) =>
          h('tr', h('td', k.replace(/_/g, ' ')), h('td', typeof v === 'object' ? JSON.stringify(v) : str(v)))))) : null,
      ],
    };
  },

  confirm_result(d) {
    return {
      title: str(d.title) || 'Confirmation',
      body: h(`span.stamp.${d.approved ? 'up' : 'down'}`, d.approved ? 'Approved' : 'Denied'),
    };
  },
};

function renderUnknown(d) {
  return {
    title: str(d.title) || 'Result',
    body: h('table.kv', h('tbody', Object.entries(d).map(([k, v]) =>
      h('tr', h('td', k), h('td', typeof v === 'object' ? JSON.stringify(v) : str(v)))))),
  };
}

function copyText(text, btn) {
  const done = () => { if (btn) { btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = 'Copy'; }, 1200); } };
  if (navigator.clipboard) navigator.clipboard.writeText(str(text)).then(done, () => {});
}

// ------------------------------------------------------------------ live clocks
// A clock counts by itself from a stored time, and stops by losing the data attribute the ticker looks
// for. One timer serves the page, and with no live clock on it there is none. Text is only written when
// it changes: on the VR panel a write is a 5.2 MB frame (see clocks.js).
const LIVE_CLOCKS = '.countdown[data-due], .countup[data-since]';
const toMs = v => (v > 1e12 ? v : v * 1000);
let coarse = false;                   // this page paints a whole frame for each change (the VR panel)
let inView = false;                   // ... and the owner is looking at it: seconds then, as on the desktop
let ticker = null;
const coarseNow = () => coarse && !inView;

/** This page paints whole frames for each change (the VR panel). Call before drawing cards. */
export function useCoarseClocks() { coarse = true; }

/** On a coarse page: is it in view? In view the clocks count in seconds, all on one tick, and the
 *  numbers are right the moment it comes into view (one paint). Out of view they go back to the
 *  shared coarse marks without writing anything, so a panel nobody sees costs what it did. The same
 *  answer again does nothing, and with no live clock there is no timer either way. */
export function clocksInView(on) {
  on = !!on;
  if (on === inView) return;
  inView = on;
  if (!coarse || !document.querySelector(LIVE_CLOCKS)) return;
  if (on) document.querySelectorAll(LIVE_CLOCKS).forEach(tickOne);
  ensureTicker(true);
}

const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };

/** A self-updating countdown element (also used by the desktop timers list). */
export function countdown(dueTs, cls = 'countdown') {
  const due = num(dueTs);
  const el = h(`span.${cls}`, due === null ? {} : { dataset: { due: String(toMs(due)) } }, '--:--');
  el.classList.add('countdown');
  tickOne(el);
  ensureTicker(coarseNow());
  return el;
}

/** A self-updating elapsed time, counting from sinceMs (the Memory tab's stopwatches, the card). */
export function countup(sinceMs, cls = 'countup') {
  const el = h(`span.${cls}`, { dataset: { since: String(sinceMs) } }, '--:--');
  el.classList.add('countup');
  tickOne(el);
  ensureTicker(coarseNow());
  return el;
}

function tickOne(el) {
  const now = Date.now();
  if (el.dataset.since !== undefined) {
    const gone = now - Number(el.dataset.since);
    setText(el, coarseNow() ? coarseUp(gone) : exactText(gone, Math.floor));
    return;
  }
  const due = Number(el.dataset.due);
  if (!el.dataset.due || !isFinite(due)) { setText(el, '--:--'); return; }
  const left = due - now;
  if (left <= 0) showTimerEnd(el, 'done', due);
  else setText(el, coarseNow() ? coarseDown(left) : exactText(left));
}

function runTicker() {
  ticker = null;
  document.querySelectorAll(LIVE_CLOCKS).forEach(tickOne);
  if (document.querySelectorAll(LIVE_CLOCKS).length) ensureTicker();
}

function ensureTicker(again = false) {
  if (ticker !== null) {
    if (!again) return;
    clearTimeout(ticker);
    ticker = null;
  }
  const now = Date.now();
  const wait = !coarseNow() ? 1000 - (now % 1000) : nextCoarseTick(Array.from(document.querySelectorAll(LIVE_CLOCKS), el => (
    el.dataset.since !== undefined ? now - Number(el.dataset.since) : Number(el.dataset.due) - now)), now);
  ticker = setTimeout(runTicker, wait);
}

// ------------------------------------------------------------------ timers ending
// Nothing about a countdown says its timer was cancelled: only the core knows, by `timer.ended`.
const REMEMBERED = 64;                // ids a page keeps, for a card drawn after the news
const timerEnds = new Map();          // timer id -> {status, ended_ts, due_ts}
const stopwatchNow = new Map();       // stopwatch id -> the newest card data
const remember = (map, id, v) => {
  map.delete(id);
  map.set(id, v);
  if (map.size > REMEMBERED) map.delete(map.keys().next().value);
};

function endLine(status, ms) {
  const when = new Date(ms).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' });
  return `${status === 'cancelled' ? 'Cancelled' : 'Finished'} ${when}`;
}

/** A finished timer shows its due time, which the page knows by itself, so the event that follows
 *  changes nothing and costs no second frame. */
const endMs = (end, dueMs) => {
  const ended = num(end.ended_ts), due = num(end.due_ts) ?? dueMs;
  if (end.status !== 'cancelled' && due !== null) return toMs(due);
  return ended !== null ? toMs(ended) : (due !== null ? toMs(due) : Date.now());
};

function showTimerEnd(cd, status, ms) {
  delete cd.dataset.due;
  const cancelled = status === 'cancelled';
  cd.classList.toggle('done', !cancelled);
  cd.classList.toggle('cancelled', cancelled);
  setText(cd, cancelled ? 'CANCELLED' : 'DONE');
  if (cd._sub) setText(cd._sub, endLine(status, ms));
}

const cardsOf = (kind, key, id) => Array.from(document.querySelectorAll(`.card[data-kind="${kind}"]`)).filter(c => c.dataset[key] === id);

/** `timer.ended` {timer_id, status:"cancelled"|"done", ended_ts, due_ts?}: every card of it stops. */
export function timerEnded(d) {
  const id = str(d && d.timer_id);
  if (!id) return;
  remember(timerEnds, id, d);
  for (const card of cardsOf('timer', 'timerId', id)) {
    const cd = card.querySelector('.countdown');
    if (cd) showTimerEnd(cd, d.status, endMs(d, null));
  }
}

/** `stopwatch.update` {card data}: every card of it follows. */
export function stopwatchUpdated(d) {
  const id = str(d && d.stopwatch_id);
  if (!id) return;
  remember(stopwatchNow, id, d);
  for (const card of cardsOf('stopwatch', 'stopwatchId', id)) {
    const box = card.querySelector('.sw');
    if (box && box._fill) box._fill(d);
  }
}

/** The same two events, from a page with no socket of its own (the desktop overlay). */
export function applyClockEvent(type, d) {
  if (type === 'timer.ended') timerEnded(d);
  else if (type === 'stopwatch.update') stopwatchUpdated(d);
}

/** Catch up with what happened while this page wasn't listening. Asks only about cards that could be
 *  wrong, so with none there is no request; a card already right repaints nothing. */
export async function syncClockCards(conn) {
  const ids = (kind, key, stale) => Array.from(document.querySelectorAll(`.card[data-kind="${kind}"]`))
    .filter(stale).map(c => c.dataset[key]).filter(Boolean);
  const timers = ids('timer', 'timerId', c => c.querySelector('.countdown[data-due]'));
  const watches = ids('stopwatch', 'stopwatchId', c => { const b = c.querySelector('.sw'); return b && b._status !== 'reset'; });
  const ask = async (type, data, each) => {
    try { for (const s of ((await conn.request(type, data)) || {}).states || []) each(s); } catch { /* it says so on hello again */ }
  };
  if (timers.length) await ask('timers.states', { timer_ids: timers }, s => { if (s.status !== 'pending') timerEnded(s); });
  if (watches.length) await ask('stopwatch.states', { stopwatch_ids: watches }, stopwatchUpdated);
}

/** A page with a socket showing cards: one subscription each, for all its cards. */
export function followClocks(conn) {
  conn.on('timer.ended', timerEnded);
  conn.on('stopwatch.update', stopwatchUpdated);
  conn.on('hello', () => syncClockCards(conn));
}

/** A card's data as it stands now, for a picture of it. */
function dataNow(kind, data) {
  if (kind === 'timer') {
    const end = timerEnds.get(str(data.timer_id));
    return end && !data.status ? { ...data, status: end.status, ended_ts: end.ended_ts } : data;
  }
  if (kind === 'stopwatch') return stopwatchNow.get(str(data.stopwatch_id)) || data;
  return data;
}

// ------------------------------------------------------------------ stopwatch card
const LAPS_SHOWN = 5;

/** Draws the box from one state; the same state again draws nothing, so nothing repaints. */
function fillStopwatch(box, s, opts) {
  const key = JSON.stringify([s.status, s.banked_s, s.run_ts, s.laps]);
  if (box._key === key) return;
  box._key = key;
  const status = s.status || 'running';
  box._status = status;
  const banked = (num(s.banked_s) || 0) * 1000;
  const run = num(s.run_ts);
  const running = status === 'running' && run !== null;
  const clock = running ? countup(toMs(run) - banked)
    : h(`span.countup${status === 'reset' ? '.done' : '.paused'}`, status === 'reset' ? 'RESET' : tenthsText(banked));
  clock.style.display = 'block';
  const line = running ? (banked ? 'Running' : `Started ${new Date(toMs(run)).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`)
    : status === 'reset' ? `Reached ${tenthsText(banked)}` : 'Paused';
  const laps = (Array.isArray(s.laps) ? s.laps : []).map(Number).filter(isFinite);
  const rows = laps.map((at, i) => h('div.swlap', h('span', `Lap ${i + 1}`), h('span', tenthsText((at - (i ? laps[i - 1] : 0)) * 1000)),
    h('span.dim', tenthsText(at * 1000)))).reverse();
  const act = (label, type) => h('button.small', { onclick: () => opts.conn.request(type, { stopwatch_id: s.stopwatch_id }).catch(() => {}) }, label);
  const buttons = opts && opts.conn && !opts.vr && !opts.compact && status !== 'reset' ? h('div.row.swbtns',
    running ? act('Pause', 'stopwatch.pause') : act('Resume', 'stopwatch.resume'),
    running ? act('Lap', 'stopwatch.lap') : null,
    act('Reset', 'stopwatch.reset')) : null;
  clear(box);
  box.append(clock, h('div.sub', line));
  if (rows.length) box.append(h('div.swlaps', rows.slice(0, LAPS_SHOWN)));
  if (rows.length > LAPS_SHOWN) box.append(h('div.sub', `and ${rows.length - LAPS_SHOWN} earlier`));
  if (buttons) box.append(buttons);
}

// ------------------------------------------------------------------ lightbox
let lightboxEl = null;
function closeLightbox() {
  if (lightboxEl) { lightboxEl.remove(); lightboxEl = null; document.removeEventListener('keydown', onLbKey); }
}
function onLbKey(e) { if (e.key === 'Escape') closeLightbox(); }

/** @param {Array<{url,thumb,title,source}>} items */
function openGallery(items, index) {
  const show = i => {
    const it = items[(i + items.length) % items.length];
    openLightbox(it.url || it.thumb, it.title || '', {
      fallback: it.thumb, source: it.source,
      nav: items.length > 1 ? { prev: () => show(i - 1), next: () => show(i + 1), pos: `${((i + items.length) % items.length) + 1} / ${items.length}` } : null,
    });
  };
  show(index);
}

export function openLightbox(src, title = '', extra = {}) {
  closeLightbox();
  const image = img(src, { alt: title, fallback: safeImg(extra.fallback) });
  lightboxEl = h('div.lightbox', { onclick: e => { if (e.target === lightboxEl) closeLightbox(); } },
    h('div.dialog',
      h('div.caption', h('span.t', title || 'Image'),
        h('button.capbtn', { title: 'Close', onclick: closeLightbox }, 'r')),
      h('div.body', image),
      h('div.foot',
        extra.nav && h('button.small', { onclick: extra.nav.prev }, '< Prev'),
        extra.nav && h('button.small', { onclick: extra.nav.next }, 'Next >'),
        extra.nav && h('span.dim', extra.nav.pos),
        h('span.grow'),
        extra.source && safeUrl(extra.source) && h('button.small', { onclick: () => openExternal(extra.source) }, 'Open source'),
        safeUrl(src) && !/127\.0\.0\.1/.test(src) && h('button.small', { onclick: () => openExternal(src) }, 'Open image'),
        h('button.small', { onclick: closeLightbox }, 'Close'))));
  document.body.append(lightboxEl);
  document.addEventListener('keydown', onLbKey);
}

/** Helpers for card renderers registered by modules (same look as the built-in cards). */
export const cardKit = {
  h, clear, str, num, img, zoomable, signed, sparkline, fmtMoney, sourcesList,
  extLink, hostOf, safeImg, safeUrl, openExternal, openLightbox, fmtTime, countdown, countup,
};

export { clear };
