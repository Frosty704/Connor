// Every module's renderer file. Import order doesn't matter; each calls defineModule().
// A module without a file here still gets a section in the Modules tab (generic settings form
// built from its settings schema). MCP-server integrations (defineIntegration) are listed too.
import './markets.js';
import './vrchat.js';
import './song_id.js';
import './live_translation.js';
import './discord.js';
import './mcp_servers.js';
import './coding_agent.js';
import './hermes.js';
import './integrations/foobar2000.js';

export { defineModule, undefineModule, moduleDef, moduleDefs } from './registry.js';
export { startUserModules, syncUserModules } from './user_loader.js';
