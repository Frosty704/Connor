// Colors: settings.ui.theme (a preset plus per-element overrides) -> the CSS variables of theme.css.
// One module for every page: the desktop window, the overlay, the VR panel and the card page.
//
// A person chooses a dozen elements. Everything else follows the element it belongs with: a token
// keeps its relation to that element, and while the element is Connor's own the token is exactly
// the value in theme.css. On the default theme nothing is set at all, so the CSS files decide.
//
// The block below is plain JSON: core/tests/test_theme.py reads it and compares it with
// core/connor/theme.py and with the :root of theme.css and panel.css.
const DATA = /*THEME-DATA*/ {
  "elements": [
    {"key": "accent", "label": "Accent", "hint": "Headings, links, group box titles and meters", "var": "--accent"},
    {"key": "window", "label": "Window background", "hint": "Around the tabs. Follows the panel background until you set it", "var": "--window", "follows": "panel"},
    {"key": "panel", "label": "Panel background", "hint": "Tab pages, cards and dialogs", "var": "--panel"},
    {"key": "field", "label": "Text boxes and chat", "hint": "Input boxes, lists and the chat transcript", "var": "--field"},
    {"key": "text", "label": "Text", "hint": "Most of what you read", "var": "--text"},
    {"key": "text_dim", "label": "Dim text", "hint": "Hints, times and labels", "var": "--text-dim"},
    {"key": "titlebar", "label": "Title bar", "hint": "The window's title bar, and the caption bars of cards and dialogs", "var": "--title-a"},
    {"key": "statusbar", "label": "Status bar", "hint": "The strip at the bottom. Follows the window background until you set it", "var": "--statusbar-bg", "follows": "window"},
    {"key": "button", "label": "Buttons", "hint": "Follows the panel background until you set it", "var": "--btn-bg", "follows": "panel"},
    {"key": "lamp", "label": "Lamps", "hint": "Status lights when they are on. Follows the accent until you set it", "var": "--lamp-on", "follows": "accent"},
    {"key": "warn", "label": "Warnings", "hint": "Amber lamps, notes and meters", "var": "--amber"},
    {"key": "error", "label": "Errors", "hint": "Red lamps, notes and meters", "var": "--red"}
  ],
  "default_preset": "connor",
  "presets": {
    "connor": {"label": "Connor (green)", "colors": {"accent": "#8fc97a", "panel": "#20271f", "field": "#0d110d", "text": "#b9d6ad", "text_dim": "#7d9872", "titlebar": "#26501f", "warn": "#c9ad5e", "error": "#c86a5c"}},
    "amber": {"label": "Amber", "colors": {"accent": "#d6a24a", "panel": "#28221a", "field": "#110d08", "text": "#dcc9a6", "text_dim": "#a38c66", "titlebar": "#5c3f14", "warn": "#e3c46e", "error": "#cf6a50"}},
    "blue": {"label": "Blue", "colors": {"accent": "#7fa8d8", "panel": "#1e2530", "field": "#0b0f16", "text": "#b5c7dd", "text_dim": "#7f92ab", "titlebar": "#1f3f6e", "warn": "#c9ad5e", "error": "#c86a5c"}},
    "red": {"label": "Red", "colors": {"accent": "#d6806f", "panel": "#2a1e1c", "field": "#120b0a", "text": "#dfbeb6", "text_dim": "#a9877f", "titlebar": "#5e2219", "warn": "#c9ad5e", "error": "#e8785a"}},
    "purple": {"label": "Purple", "colors": {"accent": "#ae92d4", "panel": "#252030", "field": "#0f0c16", "text": "#cdbfdf", "text_dim": "#9a8ca8", "titlebar": "#43286a", "warn": "#c9ad5e", "error": "#c86a5c"}},
    "grey": {"label": "Grey", "colors": {"accent": "#b4b4b4", "panel": "#252525", "field": "#101010", "text": "#c8c8c8", "text_dim": "#8e8e8e", "titlebar": "#3c3c3c", "warn": "#c9ad5e", "error": "#c86a5c"}}
  },
  "tokens": [
    ["--bg0", "#121612", "window"], ["--bg1", "#1a1f1a", "window"], ["--window", "#20271f", "window"],
    ["--panel", "#20271f", "panel"], ["--panel2", "#1c221b", "panel"], ["--field", "#0d110d", "field"],
    ["--text", "#b9d6ad", "text"], ["--text-hi", "#d8ecce", "text"], ["--text-dim", "#7d9872", "text_dim"],
    ["--accent", "#8fc97a", "accent"], ["--border", "#5e8f4e", "accent"], ["--sel", "#2f5a2a", "accent"],
    ["--hi", "#3d4d3a", "panel"], ["--hi2", "#2b3628", "panel"], ["--lo", "#070a07", "panel"], ["--lo2", "#0f140f", "panel"],
    ["--red", "#c86a5c", "error"], ["--red-bg", "#3a1c18", "error"], ["--amber", "#c9ad5e", "warn"], ["--amber-bg", "#352d16", "warn"],
    ["--ok-bg", "#1f3a1b", "accent"],
    ["--statusbar-bg", "#20271f", "statusbar"], ["--btn-bg", "#20271f", "button"],
    ["--toggle-bg", "#1a2219", "button"], ["--toggle-dither", "#1a201a", "button"],
    ["--lamp-on", "#8fc97a", "lamp"], ["--lamp-on-hi", "#c6e8b6", "lamp"], ["--lamp-on-lo", "#4d7a40", "lamp"], ["--lamp-off", "#1f281d", "panel"],
    ["--accent-hi", "#c6e8b6", "accent"], ["--accent-lo", "#4d7a40", "accent"],
    ["--amber-hi", "#ecd897", "warn"], ["--amber-lo", "#806a2a", "warn"], ["--warn-text", "#e3cf96", "warn"], ["--warn-badge", "#8c7a3e", "warn"], ["--warn-cap", "#4c4020", "warn"],
    ["--red-hi", "#eba79b", "error"], ["--red-lo", "#7a3328", "error"], ["--err-text", "#ebb3a8", "error"], ["--err-text-hi", "#f0c4bb", "error"],
    ["--err-badge", "#8a4a40", "error"], ["--err-badge-text", "#e8a698", "error"], ["--err-cap", "#55241e", "error"], ["--danger-text", "#e0a399", "error"],
    ["--title-a", "#26501f", "titlebar"], ["--title-b", "#13280f", "titlebar"], ["--title-c", "#050805", "titlebar"],
    ["--caption-a", "#24481f", "titlebar"], ["--caption-b", "#070a07", "titlebar"], ["--card-cap", "#23361f", "titlebar"],
    ["--title-off-a", "#2c352b", "panel"], ["--title-off-b", "#161b16", "panel"], ["--cap-done", "#262c25", "panel"], ["--cap-resolved", "#2a312a", "panel"],
    ["--link-visited", "#a2bf8f", "accent"], ["--placeholder", "#4f6448", "text_dim"], ["--log-debug", "#6f8a66", "text_dim"],
    ["--scroll-track", "#161b16", "panel"], ["--thumb-active", "#263024", "panel"], ["--badge-off", "#3a4636", "panel"],
    ["--row-line", "#141914", "field"], ["--row-alt", "#151a15", "field"], ["--row-hover", "#1b241a", "field"], ["--row-band", "#111611", "field"],
    ["--card-row-alt", "#1c231b", "panel"],
    ["--post-author", "#161c16", "field"], ["--post-user", "#121712", "field"], ["--post-bot", "#151b15", "field"],
    ["--dm-in", "#141a17", "field"], ["--dm-out", "#16211a", "field"], ["--dm-draft", "#191d14", "field"], ["--dm-name", "#a9c7d6", "text"],
    ["--bubble", "#1a2119", "panel"], ["--bubble-me", "#24411f", "accent"],
    ["--talk-on", "#1a2a17", "accent"], ["--talk-a", "#1d2e19", "accent"], ["--talk-b", "#182516", "accent"], ["--row-auto", "#1b2a18", "accent"],
    ["--subs-bg", "#0a0d0a", "field"], ["--subs-text", "#f0f7ea", "text"],
    ["--v-true-bg", "#3f6f33", "accent"], ["--v-true-text", "#e2f5d8", "accent"],
    ["--v-false-bg", "#7d3a31", "error"], ["--v-false-text", "#f6ddd8", "error"],
    ["--v-mixed-bg", "#7a6a30", "warn"], ["--v-mixed-text", "#f5ecc9", "warn"],
    ["--v-none-bg", "#3b4438", "panel"], ["--v-none-text", "#c7d3c1", "text"]
  ],
  "vr_tokens": [["--text", "#c8e2bc", "text"], ["--text-dim", "#8eaa83", "text_dim"]],
  "contrast": [
    ["Text on panels", "text", "panel", 4.5],
    ["Text in text boxes and chat", "text", "field", 4.5],
    ["Text on buttons", "text", "button", 4.5],
    ["Text on the status bar", "text", "statusbar", 4.5],
    ["Title bar text", "--text-hi", "titlebar", 4.5],
    ["Dim text on panels", "text_dim", "panel", 4.5],
    ["Dim text in text boxes and chat", "text_dim", "field", 4.5],
    ["Dim text on the status bar", "text_dim", "statusbar", 4.5],
    ["Accent on panels", "accent", "panel", 4.5],
    ["Warnings on panels", "warn", "panel", 3],
    ["Errors on panels", "error", "panel", 3]
  ]
} /*END-THEME-DATA*/;

export const ELEMENTS = DATA.elements;
export const PRESETS = DATA.presets;
export const DEFAULT_PRESET = DATA.default_preset;
export const TOKENS = DATA.tokens;

const CACHE_KEY = 'connor.theme';
const has = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const elementOf = key => ELEMENTS.find(e => e.key === key);

/** '#RGB', 'RRGGBB' and the like -> '#rrggbb'; null if it isn't a color. */
export function normalizeHex(v) {
  const m = typeof v === 'string' ? /^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.exec(v.trim()) : null;
  if (!m) return null;
  const hex = m[1].toLowerCase();
  return `#${hex.length === 6 ? hex : [...hex].map(c => c + c).join('')}`;
}

/** What a saved theme really says: an unknown preset or a bad color falls back to its default. */
export function cleanTheme(theme) {
  const t = theme && typeof theme === 'object' ? theme : {};
  const preset = typeof t.preset === 'string' && has(PRESETS, t.preset) ? t.preset : DEFAULT_PRESET;
  const from = t.overrides && typeof t.overrides === 'object' ? t.overrides : {};
  const overrides = {};
  for (const { key } of ELEMENTS) {
    const color = has(from, key) ? normalizeHex(from[key]) : null;
    if (color) overrides[key] = color;
  }
  return { preset, overrides };
}

export function isDefaultTheme(theme) {
  const t = cleanTheme(theme);
  return t.preset === DEFAULT_PRESET && !Object.keys(t.overrides).length;
}

/** Every element's color. */
export function elementColors(theme) {
  const { preset, overrides } = cleanTheme(theme);
  const seeds = PRESETS[preset].colors;
  const get = key => overrides[key] || seeds[key] || get(elementOf(key).follows);
  return Object.fromEntries(ELEMENTS.map(({ key }) => [key, get(key)]));
}

const CONNOR = elementColors(null);

// ------------------------------------------------------------------ color math (same as theme.py)
const rgb = c => [1, 3, 5].map(i => parseInt(c.slice(i, i + 2), 16) / 255);

function hsl(c) {
  const [r, g, b] = rgb(c);
  const hi = Math.max(r, g, b), lo = Math.min(r, g, b);
  const l = (hi + lo) / 2, d = hi - lo;
  if (d === 0) return [0, 0, l];
  const s = d / (1 - Math.abs(2 * l - 1));
  const h = hi === r ? (g - b) / d : hi === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [h * 60, s, l];
}

const clamp = v => Math.max(0, Math.min(1, v));

function fromHsl(h, s, l) {
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const hh = (h - 360 * Math.floor(h / 360)) / 60;
  const x = c * (1 - Math.abs(hh - 2 * Math.floor(hh / 2) - 1));
  const m = l - c / 2;
  const parts = [[c, x, 0], [x, c, 0], [0, c, x], [0, x, c], [x, 0, c], [c, 0, x]][Math.min(5, Math.floor(hh))];
  return `#${parts.map(v => Math.floor(clamp(v + m) * 255 + 0.5).toString(16).padStart(2, '0')).join('')}`;
}

/** `color` belongs with `seed`: move it the way `seed` moved to `to`. Exact when nothing moved. */
export function shift(color, seed, to) {
  if (to === seed) return color;
  if (color === seed) return to;
  const [h, s, l] = hsl(color);
  const [fh, fs, fl] = hsl(seed);
  const [th, ts, tl] = hsl(to);
  const ns = clamp(fs > 0 ? s * (ts / fs) : ts);
  let nl = l;
  if (tl >= fl) { if (fl < 1) nl = l + (1 - l) * (tl - fl) / (1 - fl); } else if (fl > 0) nl = l * (tl / fl);
  return fromHsl(h + (th - fh), ns, clamp(nl));
}

/** Colors can't reach inside a data: image through var(), so the pixel arrows are drawn per theme.
 *  theme.css holds the same strings for the default theme. */
function svgVars(t) {
  const pct = c => `%23${c.slice(1)}`;
  const img = (w, h, body) => `url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='${w}' height='${h}' shape-rendering='crispEdges'>${body}</svg>")`;
  const a = pct(t['--accent']);
  return {
    '--svg-up': img(7, 4, `<path fill='${a}' d='M3 0h1v1h1v1h1v1h1v1H0V3h1V2h1V1h1z'/>`),
    '--svg-down': img(7, 4, `<path fill='${a}' d='M0 0h7v1H6v1H5v1H4v1H3V3H2V2H1V1H0z'/>`),
    '--svg-left': img(4, 7, `<path fill='${a}' d='M3 0h1v7H3V6H2V5H1V4H0V3h1V2h1V1h1z'/>`),
    '--svg-right': img(4, 7, `<path fill='${a}' d='M0 0h1v1h1v1h1v1h1v1H3v1H2v1H1v1H0z'/>`),
    '--svg-select': img(16, 17, `<rect width='16' height='17' fill='${pct(t['--lo'])}'/><rect width='15' height='16' fill='${pct(t['--hi'])}'/><rect x='1' y='1' width='14' height='15' fill='${pct(t['--lo2'])}'/><rect x='1' y='1' width='13' height='14' fill='${pct(t['--hi2'])}'/><rect x='2' y='2' width='12' height='13' fill='${pct(t['--panel'])}'/><path fill='${a}' d='M4 7h7v1h-1v1H9v1H8v1H7v-1H6V9H5V8H4z'/>`),
    '--svg-check': img(7, 7, `<path fill='${a}' d='M6 0h1v3H6v1H5v1H4v1H3v1H2V6H1V5H0V2h1v1h1v1h1V3h1V2h1V1h1z'/>`),
  };
}

/** Every CSS variable of a theme. surface: 'desktop', or 'vr' for the panel's brighter text. */
export function themeVars(theme, surface = 'desktop') {
  const now = elementColors(theme);
  const out = {};
  const put = ([name, color, element]) => { out[name] = shift(color, CONNOR[element], now[element]); };
  TOKENS.forEach(put);
  if (surface === 'vr') DATA.vr_tokens.forEach(put);
  return { ...out, ...svgVars(out) };
}

// ------------------------------------------------------------------ readability
function luminance(c) {
  const [r, g, b] = rgb(c).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function contrastRatio(a, b) {
  const x = luminance(a), y = luminance(b);
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}

/** The text colors too close to what they sit on, in plain words. They only warn: it's the owner's choice. */
export function contrastWarnings(theme) {
  const now = elementColors(theme);
  const vars = themeVars(theme);
  const color = ref => (ref.startsWith('--') ? vars[ref] : now[ref]);
  const out = [];
  for (const [label, fg, bg, min] of DATA.contrast) {
    const ratio = contrastRatio(color(fg), color(bg));
    if (ratio < min) {
      const shown = (Math.floor(ratio * 10) / 10).toFixed(1);
      out.push({ label, ratio, min, text: `${label}: ${shown}:1. Aim for at least ${min}:1, or this gets hard to read.` });
    }
  }
  return out;
}

// ------------------------------------------------------------------ applying
const ALL_NAMES = Object.keys(themeVars(null, 'vr'));
let appliedKey = null;

/** Set the theme on this page. Only a real change touches the page, so a settings event about
 *  something else costs nothing, and the VR panel paints no frame for it. -> did anything change? */
export function applyTheme(theme, surface = 'desktop', remember = false) {
  const clean = cleanTheme(theme);
  const key = JSON.stringify(clean);
  if (remember) {
    try {
      if (isDefaultTheme(clean)) localStorage.removeItem(CACHE_KEY); else localStorage.setItem(CACHE_KEY, key);
    } catch { /* it's only a head start for the next launch */ }
  }
  if (key === appliedKey || (appliedKey === null && isDefaultTheme(clean))) { appliedKey = key; return false; }
  appliedKey = key;
  const root = document.documentElement.style;
  if (isDefaultTheme(clean)) {
    for (const name of ALL_NAMES) root.removeProperty(name);      // the CSS files decide
  } else {
    for (const [name, value] of Object.entries(themeVars(clean, surface))) root.setProperty(name, value);
  }
  return true;
}

/** Before settings arrive, which can be seconds while the core starts: the colors of last time. */
export function applyCachedTheme(surface = 'desktop') {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(CACHE_KEY) || 'null'); } catch { /* start plain */ }
  if (saved) applyTheme(saved, surface);
}
