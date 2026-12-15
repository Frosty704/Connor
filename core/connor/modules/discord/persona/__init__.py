"""Discord persona: reply to friends' DMs in the user's own texting style.

Modules:
  store     SQLite schema + file locations (data/persona/)
  ingest    Discord data package / DiscordChatExporter / plain-text import
  analyze   deterministic style stats + Claude-written personality profile
  retrieve  (context -> user reply) example pairs, BM25 retrieval
  search    full-text search over imported DM history (SQLite FTS5)
  media     images / GIFs in messages -> image blocks for the model
  generate  reply generation (JSON) + deterministic safety guards
  friends   friend lookup by name, alias or user id
  service   policy (per-friend auto-reply, pause, the kill switch), drafts, hub commands

See docs/discord-persona.md.
"""
