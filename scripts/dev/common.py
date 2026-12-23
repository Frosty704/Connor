"""Shared by the dev scripts: where things are, and the private terms that must never ship."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = ROOT / "core" / ".venv" / "Scripts" / "python.exe"
ELECTRON = ROOT / "app" / "node_modules" / "electron" / "dist" / "electron.exe"
BELOW_NORMAL = 0x00004000          # test runs stay out of the way of VR
PRIVATE = ROOT / "data" / "private_terms.txt"


def private_terms() -> re.Pattern | None:
    """data/private_terms.txt, one regular expression a line: friends' names, IDs, the owner's paths. It's
    in data/, so it's never in git or a release. None without it: callers say the scan didn't run."""
    if not PRIVATE.exists():
        return None
    text = PRIVATE.read_text(encoding="utf-8-sig")      # an editor's BOM would become part of the first term
    terms = [t.strip() for t in text.splitlines() if t.strip() and not t.startswith("#")]
    return re.compile("|".join(terms), re.I) if terms else None
