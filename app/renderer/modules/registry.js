// Renderer-side module registry. Each built-in module's UI file (app/renderer/modules/<id>.js)
// calls defineModule({...}) at import time; modules/index.js imports them all. User modules'
// ui.js files are loaded at runtime by user_loader.js and call api.defineModule(...). The desktop
// window and the VR panel both use this, so card renderers are available in both.
//
//   defineModule({
//     id: 'focus_timer',                    // = the Python module id
//     cards: { focus_timer: renderFn },     // card kind -> renderer (see cards.js registerCard)
//     cardOpts: { focus_timer: { label: 'focus' } },
//     section(body, mctx) { ... },          // optional: settings UI in the Modules tab
//     tab: { id, label, mount(page, ctx), show?() },   // optional: a whole tab (shown while running)
//     tabs: [tab, ...],                     // optional: instead of tab, for more than one
//     panel(conn, host) { ... },            // optional: VR panel hook (called once at panel start)
//     hotkeys: [{ key, label }],            // optional: settings holding a global hotkey, shown in the
//                                           // Bindings section of the Advanced tab (see bindings.js)
//   });
//
// mctx (section API): { conn, store, toast, module (modules.list entry), settingsPath,
//   bind(el, key, opts), field(key, label?), form(keys), lamp(st), onStatus(fn), onInfo(fn),
//   onShow(fn), isRunning(), request(cmd, data, opts) }.
// Every (re)definition dispatches `connor:module-defined` {id} on window, so open views can rebuild.
import { registerCard } from '../cards.js';

const DEFS = new Map();
const UNREG = new Map();                 // id -> card unregister functions

export function defineModule(def) {
  if (!def || !def.id) throw new Error('defineModule: id required');
  for (const f of UNREG.get(def.id) || []) f();
  DEFS.set(def.id, def);
  UNREG.set(def.id, Object.entries(def.cards || {}).map(([kind, render]) =>
    registerCard(kind, render, (def.cardOpts || {})[kind] || {})));
  if (typeof window !== 'undefined' && window.dispatchEvent) {
    window.dispatchEvent(new CustomEvent('connor:module-defined', { detail: { id: def.id } }));
  }
  return def;
}

/** Forget a module's UI (a user module was removed). */
export function undefineModule(id) {
  for (const f of UNREG.get(id) || []) f();
  UNREG.delete(id);
  const had = DEFS.delete(id);
  if (had && typeof window !== 'undefined' && window.dispatchEvent) {
    window.dispatchEvent(new CustomEvent('connor:module-defined', { detail: { id, removed: true } }));
  }
  return had;
}

export const moduleDef = id => DEFS.get(id) || null;
export const moduleDefs = () => [...DEFS.values()];
