// Loads user modules' ui.js at runtime (Connor/modules/<id>/ui.js, served by the core at
// /modules/<id>/ui.js?token=…) and hands each one the stable renderer API below. A ui.js has no
// imports of its own:
//
//   export default function register(api) {
//     api.defineModule({ id: api.moduleId, section(body, m) { ... }, cards: { my_card: d => ({ title, body }) } });
//   }
//
// api (version 1): { version, moduleId, h, clear, fmtTime, cards: {str, num, img, safeImg, safeUrl,
//   extLink, openLightbox, fmtMoney, sparkline, countdown}, defineModule(def), conn: {request, on},
//   store: {get, watch} | null, toast(text, level) }.
// A module's ui.js is imported again when its ui_version changes (Reload), and forgotten when the
// module disappears from the list (Remove).
import { h, clear, fmtTime } from '../dom.js';
import { cardKit } from '../cards.js';
import { defineModule, undefineModule } from './registry.js';

export const UI_API_VERSION = 1;
const loaded = new Map();                // id -> ui_version

export function makeApi(id, { conn, store, toast }) {
  const k = cardKit;
  return Object.freeze({
    version: UI_API_VERSION,
    moduleId: id,
    h, clear, fmtTime,
    cards: Object.freeze({ str: k.str, num: k.num, img: k.img, safeImg: k.safeImg, safeUrl: k.safeUrl, extLink: k.extLink,
      openLightbox: k.openLightbox, fmtMoney: k.fmtMoney, sparkline: k.sparkline, countdown: k.countdown }),
    defineModule(def) {
      if (!def || def.id !== id) throw new Error(`ui.js of ${id} may only define the module '${id}'`);
      return defineModule(def);
    },
    conn: Object.freeze({ request: (cmd, data, opts) => conn.request(cmd, data || {}, opts), on: (t, fn) => conn.on(t, fn) }),
    store: store ? Object.freeze({ get: key => store.get(key), watch: (key, fn) => store.watch(key, fn) }) : null,
    toast: (text, level) => (toast ? toast(text, level) : console.log(text)),
  });
}

/** Import (or re-import) the ui.js of every user module in `mods`; forget removed ones. */
export async function syncUserModules(mods, deps) {
  const { conn } = deps;
  const present = new Set();
  for (const m of mods || []) {
    if (!m.user || !m.ui_url) continue;
    present.add(m.id);
    if (loaded.get(m.id) === m.ui_version) continue;
    loaded.set(m.id, m.ui_version);
    if (!conn.port || !conn.token) continue;
    const url = `http://127.0.0.1:${conn.port}${m.ui_url}?token=${encodeURIComponent(conn.token)}&v=${encodeURIComponent(m.ui_version || '')}`;
    try {
      const mod = await import(/* @vite-ignore */ url);
      if (typeof mod.default !== 'function') throw new Error('ui.js must `export default function register(api)`');
      await mod.default(makeApi(m.id, deps));
    } catch (e) {
      console.error(`ui.js of ${m.id} failed`, e);
      if (deps.toast) deps.toast(`${m.name || m.id}: its UI failed to load (${e.message})`, 'warn');
    }
  }
  for (const id of [...loaded.keys()]) {
    if (!present.has(id)) { loaded.delete(id); undefineModule(id); }
  }
}

/** Desktop window: follow the module list in the store. */
export function startUserModules({ conn, store, toast }) {
  store.watch('modules', mods => { syncUserModules(mods, { conn, store, toast }); });
}
