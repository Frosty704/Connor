"""One-time step when profiles arrive. Nothing has to move: the owner's profile stays where it is,
general.persona stays Connor's, and the new settings keys fill in with defaults that reproduce
today. So all this does is keep a copy of the profile as it stood, once.

Safe to run twice, and to run after being interrupted: an existing backup with the same bytes is
reused, and profile.md itself is never written.
"""
from __future__ import annotations

import json
import logging
import time

from . import store

log = logging.getLogger(__name__)

VERSION = 1
MARKER = ".profiles_migrated.json"
PREFIX = "profile-before-profiles-"


def _marker():
    return store.persona_dir() / MARKER


def run() -> dict:
    """{migrated: bool, backup?: path}. A folder with no profile needs nothing and gets nothing."""
    d = store.persona_dir()
    profile = d / "profile.md"
    if not profile.exists():
        return {"migrated": False, "why": "no profile"}
    try:
        if json.loads(_marker().read_text(encoding="utf-8")).get("version", 0) >= VERSION:
            return {"migrated": False, "why": "already done"}
    except (FileNotFoundError, ValueError):
        pass
    data = profile.read_bytes()
    bdir = d / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    backup = next((p for p in sorted(bdir.glob(PREFIX + "*.md")) if p.read_bytes() == data), None)
    if backup is None:
        backup = bdir / f"{PREFIX}{time.strftime('%Y%m%d-%H%M%S')}.md"
        n = 1
        while backup.exists():
            n += 1
            backup = bdir / f"{PREFIX}{time.strftime('%Y%m%d-%H%M%S')}-{n}.md"
        tmp = backup.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(backup)
    _marker().write_text(json.dumps({"version": VERSION, "ts": time.time(), "backup": backup.name}, indent=1),
                         encoding="utf-8")
    log.info("persona profiles: kept a copy of the existing profile (%s)", backup.name)
    return {"migrated": True, "backup": str(backup)}
