"""Card PNGs on demand. Nothing here runs when a card is created: an image exists only because
someone asked for one (the `card.image` command, the `card_image` tool, a Discord send).

The picture is drawn with the real card renderer by the Electron app (app/main/cardshot.js, a
short-lived offscreen window at device scale factor 2). The core asks over the hub: Electron main
registers as a renderer (`client.register {caps:["card_render"]}`), gets `card.render
{request_id, kind, data, copy}` on its own socket and answers with `card.render.result
{request_id, ok, png_b64 | error, width, height}`. With no renderer connected, or when it stops
answering, the caller gets CardImageError with a sentence for the user, never a hang.

Files are short-lived: data/cache/card_images/, named by content, pruned after an hour and past
MAX_FILES. A recent card is named by a `ref` (`recent()`), the chat_log row id, which survives a
restart. The Discord persona only gets the kinds `cards.shareable` allows.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from . import cards, paths, theme
from .agent import history

log = logging.getLogger(__name__)

CAP = "card_render"
RENDER_TIMEOUT_S = 20.0
TTL_S = 3600.0
MAX_FILES = 40
NO_UI = "The Connor window isn't running, so I can't draw the card."
TOO_SLOW = "Drawing the card took too long."
NO_CARD = "I couldn't find that card."
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class CardImageError(ValueError):
    """str(e) is a short sentence for the user."""


def prune(folder: Path, ttl_s: float = TTL_S, max_files: int = MAX_FILES, now: float | None = None) -> int:
    """Delete images older than ttl_s, then the oldest past max_files. -> files removed."""
    now = time.time() if now is None else now
    try:
        files = sorted(((p.stat().st_mtime, p) for p in folder.glob("card-*.png")), key=lambda x: x[0], reverse=True)
    except OSError:
        return 0
    removed = 0
    for i, (mtime, p) in enumerate(files):
        if i >= max_files or now - mtime > ttl_s:
            try:
                p.unlink()
                removed += 1
            except OSError:
                log.debug("could not remove %s", p, exc_info=True)
    return removed


class CardImages:
    name = "card_images"

    def __init__(self, core, folder: Path | None = None) -> None:
        self.core = core
        self.hub = core.hub
        self.folder = Path(folder) if folder is not None else paths.CACHE / "card_images"
        self._pending: dict[str, asyncio.Future] = {}

    async def start(self) -> None:
        self.hub.command("card.image")(self._cmd_image)
        self.hub.command("card.render.result")(self._cmd_result)
        await asyncio.to_thread(prune, self.folder)

    async def stop(self) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CardImageError(NO_UI))
        self._pending.clear()

    # ------------------------------------------------------------------ drawing
    def renderer(self) -> Any:
        return next((c for c in self.hub.clients if CAP in c.caps), None)

    def _path_for(self, kind: str, data: dict) -> Path:
        # session-bound file URLs are stabilised so a restart doesn't change the name.
        # The same card in other colors is another picture; on the default colors the key is as it was
        key = {"k": kind, "d": history.stabilize(data)}
        if theme.active_key():
            key["t"] = theme.active_key()
        raw = json.dumps(key, sort_keys=True, default=str, ensure_ascii=False)
        return self.folder / f"card-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:20]}.png"

    async def render(self, kind: str, data: dict, copy: bool = False, timeout: float = RENDER_TIMEOUT_S) -> Path:
        """Draw a card -> its PNG. copy=True also puts it on the clipboard (through Electron).
        Raises CardImageError."""
        kind, data = str(kind or "text"), data or {}
        path = self._path_for(kind, data)
        if not copy and path.exists():
            path.touch()
            return path
        client = self.renderer()
        if client is None:
            raise CardImageError(NO_UI)
        loop = asyncio.get_running_loop()
        rid = self.hub.new_id("cardimg")
        fut = self._pending[rid] = loop.create_future()
        try:
            await client.send({"type": "card.render", "data": {"request_id": rid, "kind": kind, "data": data,
                                                               "copy": bool(copy)}})
            deadline = loop.time() + timeout
            while not fut.done():
                if client not in self.hub.clients:
                    raise CardImageError(NO_UI)
                left = deadline - loop.time()
                if left <= 0:
                    raise CardImageError(TOO_SLOW)
                await asyncio.wait({fut}, timeout=min(left, 0.5))
            r = fut.result()
        except CardImageError:
            raise
        except Exception as e:  # noqa: BLE001 - the socket went away mid-send
            log.info("card render request failed: %s", e)
            raise CardImageError(NO_UI) from e
        finally:
            self._pending.pop(rid, None)
        if not r.get("ok"):
            log.warning("card render failed: %s", r.get("error"))
            raise CardImageError("I couldn't draw that card.")
        png = base64.b64decode(str(r.get("png_b64") or ""))
        if not png.startswith(PNG_MAGIC):
            raise CardImageError("I couldn't draw that card.")
        await asyncio.to_thread(self._store, path, png)
        return path

    def _store(self, path: Path, png: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(png)
        tmp.replace(path)
        prune(path.parent)

    # ------------------------------------------------------------------ recent cards
    async def recent(self, limit: int = 40, shareable_only: bool = False, max_age_s: float | None = None) -> list[dict]:
        """Newest first: [{ref, card_id, kind, data, ts, label, brief}]. Connor's own preview of
        an outgoing picture (a capture card without a capture id) isn't listed."""
        now = time.time()
        out = []
        for c in await history.recent_cards(self.core, limit):
            if c["kind"] == "capture" and not c["data"].get("capture_id"):
                continue
            if shareable_only and not cards.shareable(c["kind"]):
                continue
            if max_age_s is not None and now - float(c["ts"] or 0) > max_age_s:
                continue
            out.append({**c, "label": cards.label_of(c["kind"]), "brief": cards.brief(c["kind"], c["data"])})
        return out

    async def find(self, ref: str = "latest", shareable_only: bool = False) -> dict | None:
        """A recent card by ref or card id, or the newest matching a kind or words from its title.
        "" / "latest" = the newest card."""
        want = " ".join(str(ref or "").lower().replace("_", " ").split())
        found = await self.recent(shareable_only=shareable_only)
        if not found:
            return None
        if want in ("", "latest", "last", "newest"):
            return found[0]
        for c in found:
            if want in (str(c["ref"]), str(c["card_id"] or "").lower()):
                return c
        for c in found:
            if want in (c["kind"].replace("_", " "), c["label"].lower()):
                return c
        return next((c for c in found if want in c["brief"].lower()), None)

    async def image_for(self, ref: str = "latest", shareable_only: bool = False,
                        copy: bool = False) -> tuple[dict, Path]:
        """(card, its PNG) for a recent card. Raises CardImageError."""
        card = await self.find(ref, shareable_only)
        if card is None:
            raise CardImageError(NO_CARD)
        return card, await self.render(card["kind"], card["data"], copy=copy)

    # ------------------------------------------------------------------ hub commands
    async def _cmd_image(self, data: dict, client) -> dict:
        """{kind, data} or {ref} (default: the newest card), {copy?} -> {ok, kind, url} / {ok:false, error}."""
        try:
            if data.get("kind"):
                kind = str(data["kind"])
                path = await self.render(kind, data.get("data") or {}, copy=bool(data.get("copy")))
            else:
                card, path = await self.image_for(str(data.get("ref") or ""), copy=bool(data.get("copy")))
                kind = card["kind"]
        except CardImageError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "kind": kind, "url": self.core.file_url(path)}

    def _cmd_result(self, data: dict, client) -> dict:
        fut = self._pending.get(str(data.get("request_id") or ""))
        if fut is not None and not fut.done():
            fut.set_result(data)
        return {"ok": True}


def create(core: Any) -> CardImages:
    return CardImages(core)
