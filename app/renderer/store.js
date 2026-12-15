// Shared app state mirrored from core events + helpers to bind form controls to settings.
import { isUnavailable } from './ws.js';

export function getPath(obj, path) {
  return path.split('.').reduce((o, k) => (o == null ? undefined : o[k]), obj);
}

// Same merge as the core: objects merge, everything else (lists too) is replaced.
function deepMerge(base, patch) {
  const out = { ...base };
  for (const [k, v] of Object.entries(patch)) {
    out[k] = (v && typeof v === 'object' && !Array.isArray(v) && out[k] && typeof out[k] === 'object' && !Array.isArray(out[k]))
      ? deepMerge(out[k], v) : v;
  }
  return out;
}

function nest(path, value) {
  const keys = path.split('.');
  const out = {};
  let o = out;
  keys.forEach((k, i) => { if (i === keys.length - 1) o[k] = value; else o = o[k] = {}; });
  return out;
}

export class Store {
  constructor(conn) {
    this.conn = conn;
    this.settings = null;
    this.state = { listening: false, thinking: false, speaking: false, vr: { connected: false } };
    this.secrets = null;
    this.serviceErrors = {};
    this.vrStatus = null;
    this.quota = null;
    this.ttsVoice = null;
    this.ttsStatus = null;        // tts.status: who would speak now, the Connor voice's own engine applied
    this.modules = null;          // modules.list entries (see docs/modules.md)
    this.version = null;          // the core's version (hello)
    this.listeners = new Map();
    this.confirmed = null;        // the core's last answer; this.settings = confirmed + the patches still in flight
    this.inflight = [];           // patches sent (or queued to be) and not answered yet, in order
    this.chain = Promise.resolve();

    conn.on('hello', d => {
      if (d.version) this._set('version', d.version);
      if (d.settings) this._setSettings(d.settings);
      if (d.state) this._set('state', d.state);
      this._set('serviceErrors', d.service_errors || {});
      if (Array.isArray(d.modules)) this._set('modules', d.modules);
    });
    conn.on('modules.changed', d => Array.isArray(d.modules) && this._set('modules', d.modules));
    conn.on('modules.status', d => {
      if (!this.modules || !d || !d.id) return;
      this._set('modules', this.modules.map(m => (m.id === d.id
        ? { ...m, status: d.status || m.status, running: d.running ?? m.running, enabled: d.enabled ?? m.enabled } : m)));
    });
    conn.on('settings', d => d.settings && this._setSettings(d.settings));
    conn.on('state', d => this._set('state', d));
    conn.on('secrets', d => this._set('secrets', d));
    conn.on('vr.status', d => this._set('vrStatus', d));
    conn.on('tts.quota', d => this._set('quota', d));
    conn.on('tts.voice', d => this._set('ttsVoice', d));
    conn.on('tts.status', d => this._set('ttsStatus', d));
  }

  _set(key, value) {
    this[key] = value;
    for (const fn of this.listeners.get(key) || []) { try { fn(value); } catch (e) { console.error(e); } }
  }

  /** Subscribe to a store key; called immediately when a value exists. */
  watch(key, fn) {
    if (!this.listeners.has(key)) this.listeners.set(key, new Set());
    this.listeners.get(key).add(fn);
    if (this[key] !== null && this[key] !== undefined) fn(this[key]);
    return () => this.listeners.get(key).delete(fn);
  }

  get(path) { return getPath(this.settings || {}, path); }

  /** modules.list entry for a module id (null if unknown / not loaded yet). */
  module(id) { return (this.modules || []).find(m => m.id === id) || null; }

  /** Is the module running right now (its tools, tab and commands are live)? */
  moduleRunning(id) { const m = this.module(id); return !!(m && m.running); }

  /** Re-read the module list (e.g. after an older core without modules.changed events). */
  async refreshModules() {
    try {
      const r = await this.conn.request('modules.list');
      if (r && Array.isArray(r.modules)) this._set('modules', r.modules);
    } catch { /* older core */ }
  }

  /** The core sent settings: they become the confirmed state, with our unanswered patches on top. */
  _setSettings(s) {
    this.confirmed = s;
    this._set('settings', this.inflight.reduce((acc, p) => deepMerge(acc, p), s));
  }

  /** Patch one setting by dotted path. Optimistically applies; reverts on error. */
  async patch(path, value) {
    return this.patchMany(nest(path, value));
  }

  /**
   * Applies the patch here at once, so the next read-modify-write of a list sees it, then sends
   * patches to the core one at a time, in order. On error only this patch is taken back.
   */
  patchMany(patch) {
    if (this.settings) {
      this.confirmed = this.confirmed || this.settings;
      this.inflight.push(patch);
      this._set('settings', deepMerge(this.settings, patch));
    }
    const run = async () => {
      try {
        const r = await this.conn.request('settings.update', { patch });
        this._done(patch);
        if (r && r.settings) this._setSettings(r.settings);
        return r;
      } catch (e) {
        this._done(patch);
        // re-emit settings (without this patch) so bound controls snap back
        if (this.confirmed) this._setSettings(this.confirmed);
        toast(isUnavailable(e) ? 'Core not connected - setting not saved.' : `Setting rejected: ${e.message}`, 'err');
        throw e;
      }
    };
    const result = this.chain.then(run);
    this.chain = result.catch(() => {});
    return result;
  }

  _done(patch) {
    const i = this.inflight.indexOf(patch);
    if (i >= 0) this.inflight.splice(i, 1);
  }
}

// ------------------------------------------------------------------ binding
/**
 * Bind an <input>/<select>/<textarea> to a settings path.
 * opts.parse(value)->settingValue, opts.format(settingValue)->controlValue, opts.event ('change'|'input')
 */
export function bindSetting(store, el, path, opts = {}) {
  const parse = opts.parse || (v => v);
  const format = opts.format || (v => (v === null || v === undefined ? '' : v));
  const isCheck = el.type === 'checkbox';
  const apply = () => {
    if (!store.settings) { el.disabled = true; return; }
    el.disabled = !!opts.disabled;
    if (document.activeElement === el && !isCheck && el.tagName !== 'SELECT') return;
    const v = store.get(path);
    if (isCheck) el.checked = opts.invert ? !v : !!v;
    else {
      const fv = String(format(v));
      if (el.tagName === 'SELECT' && fv && ![...el.options].some(o => o.value === fv)) {
        el.append(new Option(opts.label ? opts.label(fv) : fv, fv));
      }
      el.value = fv;
    }
    if (opts.onApply) opts.onApply(v);
  };
  store.watch('settings', apply);
  if (!store.settings) el.disabled = true;
  const commit = () => {
    const raw = isCheck ? (opts.invert ? !el.checked : el.checked) : el.value;
    const v = parse(raw);
    if (v === undefined) { apply(); return; }
    if (JSON.stringify(v) === JSON.stringify(store.get(path))) return;
    store.patch(path, v).catch(() => {});
  };
  el.addEventListener(opts.event || 'change', commit);
  if (el.tagName === 'INPUT' && !isCheck && el.type !== 'range' && !opts.event) {
    el.addEventListener('keydown', e => { if (e.key === 'Enter') el.blur(); });
  }
  return apply;
}

/**
 * Keep controls disabled while the settings they depend on make them do nothing. test(settings) ->
 * bool; reason: the short text shown meanwhile (a dim span, returned so the caller can place it).
 * Call it after binding them: bindSetting enables its control on every settings event, and
 * watchers run in the order they were added.
 */
export function enableWhen(store, test, controls, reason) {
  const note = reason ? document.createElement('span') : null;
  if (note) { note.className = 'dim hidden'; note.textContent = reason; }
  store.watch('settings', s => {
    const on = !!test(s);
    controls.forEach(c => { c.disabled = !on; });
    if (note) note.classList.toggle('hidden', on);
  });
  return note;
}

/** Bind a group of radios (same name) to a settings path. */
export function bindRadios(store, radios, path) {
  const apply = () => {
    const v = store.get(path);
    radios.forEach(r => { r.checked = r.value === String(v); r.disabled = !store.settings; });
  };
  store.watch('settings', apply);
  if (!store.settings) radios.forEach(r => { r.disabled = true; });
  radios.forEach(r => r.addEventListener('change', () => { if (r.checked) store.patch(path, r.value).catch(() => {}); }));
}

// ------------------------------------------------------------------ toasts (desktop)
let toastHost = null;
// action: { label, run } adds one button under the text (Undo); the toast stays longer so it can be pressed.
export function toast(text, level = 'info', title = '', action = null) {
  if (!toastHost) {
    toastHost = document.getElementById('toasts');
    if (!toastHost) return;
  }
  const el = document.createElement('div');
  el.className = `toast ${level}`;
  const cap = document.createElement('div');
  cap.className = 'toast-cap';
  cap.textContent = title || ({ err: 'Error', error: 'Error', warn: 'Warning', alarm: 'Alarm' }[level] || 'Connor');
  const body = document.createElement('div');
  body.className = 'toast-body';
  body.textContent = text;
  el.append(cap, body);
  if (action) {
    const act = document.createElement('div');
    act.className = 'toast-act';
    const btn = document.createElement('button');
    btn.className = 'small';
    btn.textContent = action.label;
    btn.addEventListener('click', e => { e.stopPropagation(); el.remove(); action.run(); });
    act.append(btn);
    el.append(act);
  }
  el.addEventListener('click', () => el.remove());
  toastHost.append(el);
  setTimeout(() => el.remove(), level === 'alarm' ? 20000 : action ? 12000 : 6000);
  while (toastHost.children.length > 4) toastHost.firstChild.remove();
}
