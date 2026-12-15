// Renderer side of the MCP-server integrations (core: connor/modules/mcp_servers/integrations/).
// Each integration's UI file (modules/integrations/<id>.js) calls defineIntegration({...}) at
// import time; modules/index.js imports them, so their card renderers exist on the desktop and in
// the VR panel.
//
//   defineIntegration({
//     id: 'notes',                         // = the Python integration id
//     cards: { notes_card: renderFn },     // card kind -> renderer (cards.js registerCard)
//     cardOpts: { notes_card: { label: 'notes' } },
//     section(body, ictx) { ... },         // settings/status inside the server's entry (MCP servers section)
//   });
//
// ictx: { conn, store, toast, server (the settings entry), value(key), save(patch),
//   request(cmd, data, opts), isRunning(), onInfo(fn) (mcp_servers.status entry of this server) }.
import { registerCard } from '../cards.js';

const DEFS = new Map();

export function defineIntegration(def) {
  if (!def || !def.id) throw new Error('defineIntegration: id required');
  DEFS.set(def.id, def);
  for (const [kind, render] of Object.entries(def.cards || {})) {
    registerCard(kind, render, (def.cardOpts || {})[kind] || {});
  }
  return def;
}

export const integrationDef = id => DEFS.get(id) || null;
