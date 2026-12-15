"""Persona profiles: who Connor and the Discord persona sound like.

A profile is a long `master` and a short `card`. Two surfaces pick one each, with the same options:
settings.persona.connor and settings.modules.discord.surface. Both can pick the same profile.

  store     profile files under data/persona/ (the owner's `me` stays in that folder itself)
  voice     from a surface to the text the prompt gets; the Connor wrapper; TTS override
  compiler  master -> card: the prompt, lint, the validator, token counts
  sources   what a master is made of: placeholders, quote lists, Character Card imports
  retrieve  BM25 example retrieval (pure Python), also used by the Discord module
  migrate   one-time backup of the existing profile, safe to run twice
  registry  what a module adds: the owner's examples, the Discord surface's sample reply
  service   hub commands personas.*

This lives in the core because Connor needs profiles with the Discord module off. The module uses
this package, never the reverse. See docs/discord-persona.md, section "Profiles".
"""
from __future__ import annotations

from .store import BUILTIN, exists
from .voice import Voice, connor_prompt, effective_tts, fence, resolve, strip_texting

__all__ = ["BUILTIN", "Voice", "connor_prompt", "effective_tts", "exists", "fence", "resolve", "strip_texting"]
