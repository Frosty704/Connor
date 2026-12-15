"""Azure STT usage accounting: seconds of audio streamed (session + calendar month).

Persisted in data/cache/azure_stt_usage.json as {"month": "YYYY-MM", "seconds": float}."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .. import paths

log = logging.getLogger(__name__)


class AzureSttUsage:
    def __init__(self, path: Path | None = None):
        self._path = path               # None -> paths.CACHE at call time (tests redirect it)
        self._lock = threading.Lock()
        self.session_seconds = 0.0
        self.last_seconds = 0.0

    @property
    def path(self) -> Path:
        return self._path or (paths.CACHE / "azure_stt_usage.json")

    @staticmethod
    def _month() -> str:
        return time.strftime("%Y-%m")

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if d.get("month") == self._month():
                return d
        except Exception:
            pass
        return {"month": self._month(), "seconds": 0.0}

    def month_seconds(self) -> float:
        return float(self._load().get("seconds", 0.0))

    def add(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._lock:
            self.session_seconds += seconds
            self.last_seconds = seconds
            d = self._load()
            d["seconds"] = float(d.get("seconds", 0.0)) + seconds
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(d), encoding="utf-8")
                tmp.replace(self.path)
            except OSError as e:
                log.warning("could not persist Azure STT usage: %s", e)

    def snapshot(self) -> dict:
        return {"azure_seconds_session": round(self.session_seconds, 1),
                "azure_seconds_month": round(self.month_seconds(), 1),
                "last_utterance_s": round(self.last_seconds, 1)}
