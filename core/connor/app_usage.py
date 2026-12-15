"""Which apps the user actually uses - feeds speech-recognition biasing.

* `record_launch(name)`: open_app calls this for every app it starts or brings to the front.
  Stored in data/app_usage.json as {name: {"n": launches, "last": unix time}}.
* `frequent_names(limit)`: the most-used launched apps (count decayed by age), then Steam
  games played recently (LastPlayed from the app index cache), deduped, capped.

Kept free of Windows/tool imports so the voice service can use it cheaply.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path

from . import paths

log = logging.getLogger(__name__)

PATH: Path | None = None            # tests point this at a temp file; None = data/app_usage.json
MAX_ENTRIES = 300
HALF_LIFE_DAYS = 30.0
STEAM_RECENT_DAYS = 90.0
_lock = threading.Lock()


def _path() -> Path:
    return PATH or (paths.DATA / "app_usage.json")


def _load() -> dict:
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def record_launch(name: str, now: float | None = None) -> None:
    """Count one launch/focus of `name` (index display name). Never raises."""
    name = (name or "").strip()
    if not name:
        return
    if PATH is None and "PYTEST_CURRENT_TEST" in os.environ:
        return                                      # never touch the real file from tests
    now = time.time() if now is None else now
    with _lock:
        try:
            d = _load()
            e = d.get(name) if isinstance(d.get(name), dict) else {}
            d[name] = {"n": int(e.get("n", 0)) + 1, "last": now}
            if len(d) > MAX_ENTRIES:
                keep = sorted(d.items(), key=lambda kv: -_score(kv[1], now))[:MAX_ENTRIES]
                d = dict(keep)
            p = _path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=0), encoding="utf-8")
            tmp.replace(p)
        except Exception:
            log.warning("could not record app usage", exc_info=True)


def _score(e: dict, now: float) -> float:
    age_days = max(0.0, (now - float(e.get("last", 0) or 0)) / 86400)
    return float(e.get("n", 0) or 0) * math.pow(0.5, age_days / HALF_LIFE_DAYS)


def _steam_recent(now: float) -> list[str]:
    """Steam games from the app index cache, most recently played first."""
    try:
        idx = json.loads((paths.CACHE / "apps.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    cutoff = now - STEAM_RECENT_DAYS * 86400
    games = [(int(a.get("last_played") or 0), a.get("name", "")) for a in idx.get("apps", [])
             if a.get("kind") == "steam"]
    return [n for t, n in sorted(games, reverse=True) if t > cutoff and n]


def frequent_names(limit: int = 50, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    d = _load()
    launched = [n for n, e in sorted(d.items(), key=lambda kv: -_score(kv[1], now))
                if isinstance(e, dict) and _score(e, now) > 0.05]
    out, seen = [], set()
    for n in launched + _steam_recent(now):
        k = n.casefold()
        if k not in seen:
            seen.add(k)
            out.append(n)
        if len(out) >= limit:
            break
    return out
