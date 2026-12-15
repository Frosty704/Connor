// Settings controls for module sections, bound to settings.modules.<id>.<key>.
//   schemaForm(mctx, keys?)  -> a .form grid built from the module's JSON schema (pydantic):
//     boolean -> checkbox, integer/number -> number input (minimum/maximum honoured),
//     enum (Literal) or `options` -> select (`labels` names the values), array of strings ->
//     textarea (one per line), string -> text (`required`: an empty value is refused).
//     Fields marked {"hidden": true} or {"deprecated": true} in the schema are skipped, and so are
//     {"advanced": true} ones: the Advanced tab draws those (tabs/advanced.js), so each has one control.
//     Field title / description come from pydantic Field(title=..., description=...).
import { h } from '../dom.js';
import { bindSetting } from '../store.js';
import { modelPicker } from '../model_picker.js';

const humanize = k => String(k).replace(/_/g, ' ').replace(/^./, c => c.toUpperCase());

/** Resolve a schema property (follows $ref / anyOf with null). */
export function resolve(schema, prop) {
  let p = prop || {};
  if (p.$ref && schema.$defs) p = schema.$defs[p.$ref.split('/').pop()] || p;
  if (Array.isArray(p.anyOf)) {
    const nn = p.anyOf.find(x => x.type !== 'null') || {};
    p = { ...nn, ...p, anyOf: undefined, nullable: p.anyOf.some(x => x.type === 'null') };
  }
  return p;
}

/** The row label: pydantic's automatic title is "Field Name"; an explicit Field(title=...) wins. */
export function labelOf(key, p) {
  const auto = String(key).split('_').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
  return `${p.title && p.title !== auto ? p.title : humanize(key)}:`;
}

export function control(mctx, key, prop) {
  const path = `${mctx.settingsPath}.${key}`;
  const store = mctx.store;
  const p = prop || {};
  if (p.type === 'boolean') {
    const el = h('input', { type: 'checkbox' });
    bindSetting(store, el, path);
    return h('label.check', el, p.description || '');
  }
  // a model is two settings (a provider and a model id) that change together: the picker draws both, from the model's
  // setting, which names the provider's as `provider_key`
  if (p.provider_key && mctx.conn) {
    return modelPicker(mctx, { providerPath: `${mctx.settingsPath}.${p.provider_key}`, modelPath: path, blank: p.blank || 'Fast model (default)' });
  }
  // a pair of whole numbers (a range, as seconds from, to): two boxes, saved in order
  if (p.type === 'array' && Array.isArray(p.prefixItems) && p.prefixItems.length === 2 && p.prefixItems.every(x => x.type === 'integer' || x.type === 'number')) {
    const lo = h('input', { type: 'number', min: 0, step: 1, style: { width: '70px' } });
    const hi = h('input', { type: 'number', min: 0, step: 1, style: { width: '70px' } });
    store.watch('settings', () => {
      const v = store.get(path) || p.default || [0, 0];
      if (document.activeElement !== lo) lo.value = v[0];
      if (document.activeElement !== hi) hi.value = v[1];
      lo.disabled = hi.disabled = !store.settings;
    });
    const save = () => {
      const a = Math.max(0, Math.round(+lo.value || 0)), b = Math.max(0, Math.round(+hi.value || 0));
      store.patch(path, [Math.min(a, b), Math.max(a, b)]).catch(() => {});
    };
    lo.addEventListener('change', save);
    hi.addEventListener('change', save);
    return h('div.row', lo, h('span', 'to'), hi);
  }
  const choices = Array.isArray(p.enum) ? p.enum : p.options;
  if (Array.isArray(choices)) {
    const el = h('select', choices.map(v => h('option', { value: String(v) }, String((p.labels && p.labels[v]) ?? v))));
    bindSetting(store, el, path, { parse: v => (p.type === 'integer' ? parseInt(v, 10) : v) });
    return el;
  }
  if (p.type === 'integer' || p.type === 'number') {
    const min = p.minimum ?? p.exclusiveMinimum ?? p.ui_min, max = p.maximum ?? p.exclusiveMaximum ?? p.ui_max;
    const el = h('input', { type: 'number', min, max, step: p.type === 'integer' ? 1 : 'any' });
    bindSetting(store, el, path, { parse: v => {
      if (v === '' || !isFinite(+v)) return p.nullable && v === '' ? null : undefined;
      let n = +v;
      if (min !== undefined) n = Math.max(min, n);
      if (max !== undefined) n = Math.min(max, n);
      return p.type === 'integer' ? Math.round(n) : n;
    } });
    return el;
  }
  if (p.type === 'array') {
    const el = h('textarea', { rows: 3, spellcheck: false, style: { width: '100%' } });
    bindSetting(store, el, path, {
      parse: v => [...new Set(String(v).split(/\r?\n/).map(s => s.trim()).filter(Boolean))],
      format: v => (Array.isArray(v) ? v.join('\n') : ''),
    });
    return el;
  }
  const el = h('input', { type: 'text', spellcheck: false, style: { width: '100%' } });
  bindSetting(store, el, path, { parse: v => {
    const empty = !String(v).trim();
    if (empty && p.required) return undefined;
    return p.nullable && empty ? null : String(v);
  } });
  return el;
}

/** Form grid for the given keys (default: every visible field of the module's schema). */
export function schemaForm(mctx, keys) {
  const schema = (mctx.module && mctx.module.settings_schema) || null;
  if (!schema || !schema.properties) return null;
  const props = schema.properties;
  const list = (keys || Object.keys(props)).filter(k => props[k] && !props[k].hidden && !props[k].deprecated && !props[k].advanced);
  if (!list.length) return null;
  const rows = [];
  for (const k of list) {
    const p = resolve(schema, props[k]);
    rows.push(h('label', labelOf(k, p)), control(mctx, k, p));
    if (p.type !== 'boolean' && p.description) rows.push(h('span'), h('div.hint', p.description));
  }
  return h('div.form', rows);
}
