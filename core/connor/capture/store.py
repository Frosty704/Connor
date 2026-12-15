"""Capture store: hand-frame VR shots, full VR frames and desktop screenshots.

Files: data/captures/<id>.png (+ .json metadata). Ids are time-sortable.
"""
from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, List, Optional

from .. import paths

log = logging.getLogger(__name__)

_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,80}")     # what save() makes (20261215-010203-123, -1): no separators, no dots
TOMBSTONES = ".deleted-ids"                       # in the captures folder: ids that were deleted, one a line
MAX_TOMBSTONES = 5000


@dataclass
class Capture:
    id: str
    path: Path
    source: str          # "vr_frame" | "vr_full" | "desktop" | "clipboard" | "upload"
    ts: float
    width: int
    height: int
    meta: dict

    def to_dict(self, core=None) -> dict:
        d = asdict(self)
        d["path"] = str(self.path)
        d["capture_id"] = self.id
        if core is not None:
            d["url"] = core.file_url(self.path)
        return d


class CaptureStore:
    def __init__(self, root: Path = paths.CAPTURES):
        self.root = root
        self._lock = threading.Lock()

    def save(self, image: Any, source: str, meta: dict | None = None) -> Capture:
        """image: PNG/JPEG bytes or a PIL.Image."""
        from PIL import Image

        if isinstance(image, (bytes, bytearray)):
            img = Image.open(io.BytesIO(image))
        else:
            img = image
        self.root.mkdir(parents=True, exist_ok=True)
        with self._lock:
            cid = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time()*1000) % 1000:03d}"
            path = self.root / f"{cid}.png"
            n = 1
            while path.exists():
                path = self.root / f"{cid}-{n}.png"
                n += 1
            cid = path.stem
            img.save(path, "PNG")
        cap = Capture(cid, path, source, time.time(), img.width, img.height, meta or {})
        path.with_suffix(".json").write_text(json.dumps(
            {"source": source, "ts": cap.ts, "width": cap.width, "height": cap.height, "meta": cap.meta}))
        return cap

    def get(self, cid: str) -> Capture | None:
        path = self.root / f"{cid}.png"
        if not path.exists() or "/" in cid or "\\" in cid:
            return None
        meta_path = path.with_suffix(".json")
        m = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        return Capture(cid, path, m.get("source", "unknown"), m.get("ts", path.stat().st_mtime),
                       m.get("width", 0), m.get("height", 0), m.get("meta", {}))

    def list(self, limit: int = 50) -> list[Capture]:
        files = sorted(self.root.glob("*.png"), reverse=True)[:limit]
        return [c for c in (self.get(f.stem) for f in files) if c]

    def latest(self, max_age_s: float | None = None, source: str | None = None) -> Capture | None:
        for c in self.list(20):
            if source and c.source != source:
                continue
            if max_age_s is None or time.time() - c.ts <= max_age_s:
                return c
            return None
        return None

    # ------------------------------------------------------------------ deleting
    def _png_for(self, cid: Any) -> Path | None:
        """The PNG of a capture id, only when the id is a plain name and the file would sit directly in
        the captures folder (no separators, no dots, not a link out of it). Anything else -> None."""
        if not isinstance(cid, str) or not _ID_RE.fullmatch(cid):
            return None
        root = self.root.resolve()
        p = root / f"{cid}.png"
        try:
            if p.is_symlink() or p.resolve().parent != root:
                return None
        except OSError:
            return None
        return p

    def ids(self) -> List[str]:
        """Every capture id on disk, newest first."""
        if not self.root.is_dir():
            return []
        return [p.stem for p in sorted(self.root.glob("*.png"), reverse=True)
                if self._png_for(p.stem) is not None and p.is_file()]

    def stats(self) -> dict:
        """{count, bytes}: what Delete all would remove (each image and its metadata file)."""
        n = size = 0
        for cid in self.ids():
            p = self._png_for(cid)
            if p is None:
                continue
            n += 1
            for f in (p, p.with_suffix(".json")):
                try:
                    size += f.stat().st_size
                except OSError:
                    pass
        return {"count": n, "bytes": size}

    def _tombstones(self) -> List[str]:
        try:
            text = (self.root / TOMBSTONES).read_text(encoding="utf-8")
        except OSError:
            return []
        return [x for x in text.split() if _ID_RE.fullmatch(x)]

    def was_deleted(self, cid: Any) -> bool:
        """True when this id was a capture that has been deleted (so a tool can say so plainly, instead of
        'not found'). The ids are kept in a small text file in the captures folder."""
        p = self._png_for(cid)
        return p is not None and not p.exists() and cid in self._tombstones()

    def delete(self, ids: Optional[List[str]] = None, all: bool = False) -> dict:
        """Delete captures: each one's image and its metadata file. Only files directly inside the
        captures folder are ever touched: an id that isn't a plain name there is refused.
        -> {deleted: [ids], missing: [ids], refused: [ids], failed: [ids], bytes: freed}"""
        want = self.ids() if all else [x for x in dict.fromkeys(ids or [])]
        out: dict = {"deleted": [], "missing": [], "refused": [], "failed": [], "bytes": 0}
        with self._lock:
            for cid in want:
                p = self._png_for(cid)
                if p is None:
                    out["refused"].append(cid if isinstance(cid, str) else str(cid))
                    continue
                if not p.is_file():
                    out["missing"].append(cid)
                    continue
                size = 0
                try:
                    size += p.stat().st_size
                    p.unlink()
                except OSError:
                    log.warning("could not delete capture %s", cid, exc_info=True)
                    out["failed"].append(cid)
                    continue
                meta = p.with_suffix(".json")
                try:
                    size += meta.stat().st_size
                    meta.unlink()
                except OSError:
                    pass                      # no metadata file, or one that won't go: the image is what mattered
                out["deleted"].append(cid)
                out["bytes"] += size
            if out["deleted"]:
                self._remember_deleted(out["deleted"])
        return out

    def _remember_deleted(self, ids: List[str]) -> None:
        keep = (self._tombstones() + ids)[-MAX_TOMBSTONES:]
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / TOMBSTONES).write_text("\n".join(keep) + "\n", encoding="utf-8")
        except OSError:
            log.warning("could not write the deleted-captures list", exc_info=True)


store = CaptureStore()
