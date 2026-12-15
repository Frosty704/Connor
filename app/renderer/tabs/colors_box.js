// The Colors box of the General tab: settings.ui.theme, a preset plus the owner's own colors.
// It sits in General, in plain view: this is a choice of how Connor looks, with a preview and a
// row per element, not one of the single tuning knobs the Advanced tab draws from the schema.
//
// Dragging in the color picker only previews, in this window. Letting go saves, and only then do
// the overlay, the VR panel and the core hear of it: the panel paints one frame per change, and a
// drag mustn't stream them into the headset.
import { h, clear } from '../dom.js';
import { bindSetting } from '../store.js';
import { DEFAULT_PRESET, ELEMENTS, PRESETS, applyTheme, cleanTheme, contrastWarnings, elementColors, isDefaultTheme,
  normalizeHex } from '../theme.js';

const ARM_MS = 3000;

export function colorsBox(ctx) {
  const { store } = ctx;
  const saved = () => cleanTheme(store.get('ui.theme'));

  const badNote = h('div.hint.hidden', { style: { marginTop: '4px' } }, 'That isn’t a color. Use # and six hex digits.');
  const warnBox = h('div.note.warn.colorwarn.hidden', { style: { marginTop: '6px' } });
  const drawWarnings = theme => {
    const warnings = contrastWarnings(theme);
    clear(warnBox);
    warnBox.classList.toggle('hidden', !warnings.length);
    if (warnings.length) warnBox.append(h('div', 'Hard to read, though it’s yours to choose:'), ...warnings.map(w => h('div', w.text)));
  };

  const presetSel = h('select', { dataset: { preset: '1' } },
    Object.entries(PRESETS).map(([id, p]) => h('option', { value: id }, p.label)));
  bindSetting(store, presetSel, 'ui.theme.preset', { format: v => cleanTheme({ preset: v }).preset });

  const rowSync = [];
  const rows = ELEMENTS.map(el => {
    const path = `ui.theme.overrides.${el.key}`;
    const resolved = () => elementColors(saved())[el.key];
    // the color already showing isn't a choice: Default stays off until one is made
    const parse = v => {
      const color = normalizeHex(v);
      badNote.classList.toggle('hidden', !!color);
      if (!color) return undefined;
      return color === resolved() ? undefined : color;
    };
    const picker = h('input', { type: 'color', title: `${el.label}: pick a color` });
    const hex = h('input.colorhex', { type: 'text', maxlength: '7', spellcheck: 'false', title: 'A color as # and six hex digits' });
    const reset = h('button.small', { title: `Back to the preset’s ${el.label.toLowerCase()}`, onclick: () => store.patch(path, null).catch(() => {}) }, 'Default');
    bindSetting(store, picker, path, { format: resolved, parse });
    bindSetting(store, hex, path, { format: resolved, parse });
    hex.addEventListener('blur', () => { if (!normalizeHex(hex.value)) hex.value = resolved(); });
    picker.addEventListener('input', () => {
      const color = normalizeHex(picker.value);
      if (!color) return;
      const preview = saved();
      preview.overrides[el.key] = color;
      hex.value = color;
      applyTheme(preview, 'desktop');
      drawWarnings(preview);
    });
    rowSync.push(() => { reset.disabled = !store.settings || !saved().overrides[el.key]; });
    return h('div.colorrow', { dataset: { el: el.key }, title: el.hint }, h('label', `${el.label}:`), picker, hex, reset);
  });

  let armed = null;
  const disarm = () => { clearTimeout(armed); armed = null; resetAll.textContent = 'Reset all'; };
  const resetAll = h('button.small', {
    dataset: { reset: '1' },
    title: 'Back to Connor’s green, without your own colors',
    onclick: () => {
      if (!armed) { resetAll.textContent = 'Click to reset'; armed = setTimeout(disarm, ARM_MS); return; }
      disarm();
      store.patchMany({ ui: { theme: { preset: DEFAULT_PRESET, overrides: null } } }).catch(() => {});
    },
  }, 'Reset all');

  const preview = h('div.colorpreview',
    h('div.card',
      h('div.card-cap', h('span.ttl', 'Preview'), h('span.kind', 'card')),
      h('div.card-body',
        h('p', 'Text reads like this.'),
        h('div.sub', 'Dim text reads like this.'),
        h('div.row', { style: { marginTop: '.5em' } }, h('span.lamp.on'), h('span.lamp.warn'), h('span.lamp.err')))),
    h('div.row', { style: { marginTop: '6px' } }, h('button', { type: 'button' }, 'Button'), h('button.default', { type: 'button' }, 'Default button')));

  store.watch('settings', () => {
    rowSync.forEach(fn => fn());
    const theme = saved();
    resetAll.disabled = !store.settings || isDefaultTheme(theme);
    drawWarnings(theme);
  });

  return h('fieldset', { dataset: { sec: 'colors' } }, h('legend', 'Colors'),
    h('div.colortop',
      h('div.col.grow',
        h('div.row', h('label', 'Preset:'), presetSel, resetAll),
        h('div.hint', 'Applies at once and stays, in this window, the desktop overlay, the VR panel, VR pop-ups and card pictures. '
          + 'What is already showing in the headset keeps its colors until it is next drawn.'),
        h('div.hint', 'Another preset keeps your own colors. Default takes one color back to the preset. Hold the pointer over a row to see what it colors.')),
      preview),
    h('div.colorgrid', rows),
    badNote,
    warnBox);
}
