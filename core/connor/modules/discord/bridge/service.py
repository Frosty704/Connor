"""discord_bridge service: the chosen Discord build (settings bridge_build) on a hidden desktop,
driven by UIA.

Public API (used by the persona engine - keep stable):

    bridge.on_incoming(cb)                       # cb: async (friend, msg)
    await bridge.recent_messages(friend, limit)  # oldest first
    await bridge.send(friend, text, reply_to=None) -> bool   # a GIF = its URL as text
    bridge.outgoing(friend, text) -> str         # the text with that friend's prefix
    await bridge.favorite_gifs(refresh=False)    # [{slug, title, url|None}], cached 6 h
    await bridge.send_favorite_gif(friend, slug) -> bool   # picks it in the GIF picker
    bridge.known_groups() -> list                # [{id, name, configured}] group DMs seen or set up
    bridge.status -> dict

`friend` is a name, or a group DM's key "group:<channel id>" (../common.py). For a group, the
callback gets the owner's messages too (author "me"): the persona has to know they spoke.

msg dicts: {author, name, text, ts, id, attachments: [{url, kind, name}], reply_to?, reply_to_name?}

Hub commands: discord_bridge.status / .start / .stop / .show / .hide / .favorite_gifs / .send_favorite_gif
/ .groups / .builds. Event discord_bridge.groups {groups}: the list changed.

Threading: one worker thread owns every UIA/COM object. It attaches itself to
the hidden desktop (SetThreadDesktop) before touching COM, serves jobs from a
queue and polls for incoming DMs between jobs.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import queue
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

from .... import paths
from ..common import apply_prefix, chat_prefix, group_id, group_key, is_group
from . import winapi
from .client import DiscordUI, NotReady, dm_entries, message_list, norm, parse_messages, unread_strip

log = logging.getLogger(__name__)

BASE_FLAGS = ["--force-renderer-accessibility"]
READY_TIMEOUT_S = 90.0
READY_WAIT_S = 45.0           # a send waits this long for a starting/restarting client
MAX_RELAUNCHES = 3            # per 10 minutes
GIF_CACHE_TTL_S = 7 * 86400   # favorites cache is "fresh" for 7 days (older: still returned, status stale)
FAV_REFRESH_EVERY_S = 86400   # background re-read at most daily...
FAV_IDLE_S = 600              # ...and only after 10 min without DM activity (reads take minutes)
FAV_CHECK_S = 300             # how often the maintenance ticker checks
MEDIA_MAX_ITEMS = 3           # incoming media resolved per read / batch of new messages
MEDIA_BUDGET_S = 10.0
FAV_RETRY_S = 1800            # unfinished read (partial progress saved): resume every 30 min when idle
FAV_PARTIAL_MAX_AGE_S = 2 * 86400   # partial progress older than this is discarded
FAV_CHUNK_S = 45.0            # favorites are read in chunks of this many seconds (worker polls in between;
                              # reopening DM + picker costs ~8 s per chunk live)

IncomingCb = Callable[[str, dict], Awaitable[Any]]


class OwnClientOpen(RuntimeError):
    """The chosen build is running as the user's own client: it's neither closed nor started over."""


def _cfg(core, key: str, default):
    try:
        from ..settings import section
        return getattr(section(core.settings.s), key, default)
    except Exception:
        return default


def _chosen_build(core) -> str:
    return winapi.build_of(_cfg(core, "bridge_build", winapi.DEFAULT_BUILD)).id


# --------------------------------------------------------------------------- live backend
class LiveBackend:
    def __init__(self, desktop: winapi.HiddenDesktop | None, build: str):
        from .uia import LiveTree
        self.desktop = desktop            # None -> user's default desktop (visible mode)
        self.build = build
        self.tree = LiveTree()
        self._hwnd = 0

    def window(self) -> int | None:
        if self._hwnd and winapi.is_window(self._hwnd):
            _t, cls, _pid, exe = winapi.window_info(self._hwnd)
            if cls == "Chrome_WidgetWin_1" and winapi.is_build_exe(exe, self.build):
                return self._hwnd
        hwnds = self.desktop.windows() if self.desktop else winapi.top_level_windows()
        self._hwnd = winapi.find_main_window(hwnds, self.build) or 0
        return self._hwnd or None

    def snapshot(self, hwnd: int):
        return self.tree.snapshot(hwnd)

    def title(self, hwnd: int) -> str:
        import win32gui
        try:
            return win32gui.GetWindowText(hwnd)
        except Exception:
            return ""

    # Input is only ever posted to the hidden desktop (visible mode = read-only).
    def post_char(self, hwnd: int, ch: str) -> None:
        if self.desktop is not None:
            winapi.post_char(hwnd, ch)

    def post_key(self, hwnd: int, vk: int) -> None:
        if self.desktop is not None:
            winapi.post_key(hwnd, vk)

    def select_all(self, hwnd: int) -> bool:
        return self.desktop is not None and winapi.post_ctrl_combo(hwnd, ord("A"))

    def activate(self, hwnd: int) -> None:
        # Only ever on the hidden desktop: there it can't touch the user's foreground.
        if self.desktop is not None:
            winapi.activate_hidden(hwnd)

    def click(self, hwnd: int, x: int, y: int) -> None:
        if self.desktop is not None:
            winapi.post_click(hwnd, x, y)

    def right_click(self, hwnd: int, x: int, y: int) -> None:
        if self.desktop is not None:
            winapi.post_right_click(hwnd, x, y)

    def wheel(self, hwnd: int, x: int, y: int, delta: int) -> None:
        if self.desktop is not None:
            winapi.post_wheel(hwnd, x, y, delta)

    def paste_image(self, hwnd: int, path: str, until: Callable[[], bool], timeout: float = 4.0) -> bool:
        """Image on the clipboard -> posted Ctrl+V into the (focused) composer -> wait for
        `until()` (upload preview). The user's clipboard is restored afterwards, always."""
        if self.desktop is None:
            return False
        from ....tools.pc import _win
        with _win.clipboard_image(path):
            winapi.post_ctrl_combo(hwnd, ord("V"))
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    if until():
                        return True
                except NotReady:
                    pass
                time.sleep(0.2)
        return False

    def capture(self, hwnd: int):
        """(PIL image, (window left, top)) of the hidden window, guarding against PrintWindow's
        stale frames on a non-input desktop: repaint + 1 px size nudge, then two captures
        must agree (else one more after a pause). Read-only apart from the nudge."""
        if self.desktop is None:
            return None
        from PIL import ImageChops
        r = winapi.window_rect(hwnd)
        if not r:
            return None
        winapi.force_repaint(hwnd)
        winapi.nudge_size(hwnd)
        a = winapi.capture_image(hwnd)
        winapi.force_repaint(hwnd, settle=0.2)
        b = winapi.capture_image(hwnd)
        if a is None or b is None:
            return (b or a, (r[0], r[1])) if (a or b) else None
        if a.size == b.size and ImageChops.difference(a, b).getbbox() is None:
            return b, (r[0], r[1])
        time.sleep(0.5)
        c = winapi.capture_image(hwnd)
        return (c or b), (r[0], r[1])

    def file_dialog(self, hwnd: int, path: str, timeout: float = 6.0) -> bool:
        """Discord's native "Upload a File" dialog (opens on the hidden desktop): set the file
        name and press Open via window messages. True once the dialog has closed."""
        if self.desktop is None:
            return False
        pid = winapi.window_info(hwnd)[2] or None
        end = time.monotonic() + timeout
        dlg = None
        while time.monotonic() < end and dlg is None:
            dlg = winapi.find_file_dialog(self.desktop.windows(), pid)
            if dlg is None:
                time.sleep(0.25)
        if dlg is None:
            return False
        time.sleep(0.4)                                   # let the dialog finish initialising
        if not winapi.submit_file_dialog(dlg, path):
            return False
        while time.monotonic() < end + 4.0:
            if not winapi.is_window(dlg):
                return True
            time.sleep(0.2)
        return False

    def cancel_file_dialog(self, hwnd: int) -> None:
        if self.desktop is None:
            return
        dlg = winapi.find_file_dialog(self.desktop.windows(), winapi.window_info(hwnd)[2] or None)
        if dlg:
            import win32con
            winapi.user32.PostMessageW(dlg, win32con.WM_COMMAND, 2, 0)      # IDCANCEL

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def now(self) -> float:
        return time.monotonic()


# --------------------------------------------------------------------------- worker
class _Worker(threading.Thread):
    def __init__(self, bridge: "DiscordBridge", hidden: bool, make_backend=None):
        super().__init__(name="discord-bridge", daemon=True)
        self.bridge = bridge
        self.hidden = hidden
        self.make_backend = make_backend
        self.jobs: "queue.Queue[tuple[Callable, concurrent.futures.Future] | None]" = queue.Queue()
        self.ready = threading.Event()
        self.ui: DiscordUI | None = None
        self.error = ""

    def submit(self, fn: Callable[[DiscordUI], Any]) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.jobs.put((fn, fut))
        return fut

    def shutdown(self) -> None:
        self.jobs.put(None)

    def run(self) -> None:
        try:
            if self.make_backend is not None:
                backend = self.make_backend()
            else:
                desk = self.bridge.desktop if self.hidden else None
                if desk is not None and not desk.attach_current_thread():
                    raise RuntimeError("SetThreadDesktop failed")
                backend = LiveBackend(desk, self.bridge._build)
            self.ui = DiscordUI(backend, typing_cps=float(_cfg(self.bridge.core, "bridge_typing_cps", 14.0)))
            self.ui.media_dir = str(self.bridge.media_dir) if self.bridge.media_dir else None
        except Exception as e:
            self.error = f"worker init failed: {e!r}"
            log.exception("discord bridge worker init failed")
            self.ready.set()
            return
        self.ready.set()
        next_poll = 0.0
        while True:
            timeout = max(0.0, next_poll - time.monotonic())
            try:
                item = self.jobs.get(timeout=timeout)
            except queue.Empty:
                item = ()
            if item is None:
                break
            if item:
                fn, fut = item
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn(self.ui))
                    except BaseException as e:   # noqa: BLE001 - forwarded to the awaiting caller
                        fut.set_exception(e)
                continue
            if self.bridge._worker is not self:      # replaced: two pollers fight over the status
                break
            if self.bridge._mode not in ("hidden", "visible"):
                # still starting: start_bridge's own job waits for the window. Polling now only
                # produced a spurious "window not found" right after every launch.
                next_poll = time.monotonic() + 0.1
                continue
            try:
                self.bridge._poll(self.ui)
            except NotReady as e:
                self.bridge._note_error(str(e))
                self.bridge._maybe_relaunch()
            except Exception as e:
                log.exception("discord bridge poll failed")
                self.bridge._note_error(f"poll: {e!r}")
            next_poll = time.monotonic() + float(_cfg(self.bridge.core, "bridge_poll_s", 6.0))
        if isinstance(self.ui.b, LiveBackend):      # only balance a CoInitialize we did
            try:
                import comtypes
                comtypes.CoUninitialize()
            except Exception:
                pass


# --------------------------------------------------------------------------- service
class DiscordBridge:
    name = "discord_bridge"

    def __init__(self, core, make_backend=None, launcher=None):
        self.core = core
        self.hub = core.hub
        self.desktop = winapi.HiddenDesktop()
        self._make_backend = make_backend          # tests inject a fake backend
        self._launcher = launcher                  # tests inject a fake launcher
        self._build = _chosen_build(core)          # the build this bridge runs; see _follow_setting
        self._shown = False                        # this bridge put the client on the user's desktop (Show)
        self._own_client = ""                      # why it won't start: the build is the user's own client
        self._worker: _Worker | None = None
        self._callbacks: list[IncomingCb] = []
        self._lock = asyncio.Lock()
        self._mode = "stopped"                     # stopped|starting|hidden|visible|error
        self._last_error = ""
        self._logged_in: bool | None = None
        self._account: dict = {}
        self._channel: str | None = None
        self._unread: list = []
        self._last_poll = 0.0
        self._poll_ms = 0
        self._pid: int | None = None
        self._version = ""
        self._seen: dict[str, int] = {}            # norm(display) -> highest message id handled
        self._active_until = 0.0
        self._sends: deque[float] = deque()
        self._last_send = 0.0
        self._relaunches: deque[float] = deque()
        self._gif_lock = asyncio.Lock()
        self.last_send_status = ""                 # confirmed | unconfirmed | failed (last send*)
        self.last_reply: dict = {}                 # last send(): {wanted, opened, verified, why}
        self._fav_task: asyncio.Task | None = None
        self._fav_tick: asyncio.Task | None = None
        self._start_task: asyncio.Task | None = None   # start triggered by a send (ensure_ready)
        self._fav_state: dict = {"refreshing": False, "progress_pct": 0.0, "read": 0}
        self._fav_last_attempt = 0.0               # wall time of the last favorites read (ok or not)
        self._last_dm_activity = 0.0               # monotonic: last incoming DM / read / send
        self._point_caches()                       # favorite GIFs and groups, per build
        self.gif_debug_path = paths.LOGS / "discord_gif_picker_debug.txt"   # UIA dump (+ .png) when reading fails
        self.shot_path = paths.DATA / "shots" / "bridge.png"
        self.image_debug_path = paths.LOGS / "discord_send_image_debug.txt"
        self.media_dir = paths.CACHE / "incoming_media"          # crops of incoming images/GIFs
        self.media_debug_path = paths.LOGS / "discord_media_debug.txt"
        self.last_shot_title = ""
        self._groups_seen: dict[str, str] = self._read_groups()   # channel ID -> name
        self._register_commands()

    def _point_caches(self) -> None:
        """A build has its own login, maybe another account, so its own lists. Stable keeps the
        plain file names it always had. A fake client's groups stay out of the real cache."""
        tag = "" if self._build == winapi.DEFAULT_BUILD else f"_{self._build}"
        self.gif_cache_path = paths.CACHE / f"discord_favorite_gifs{tag}.json"
        self.gif_partial_path = paths.CACHE / f"discord_favorite_gifs{tag}.partial.json"   # unfinished read
        self.groups_path = None if self._make_backend else paths.CACHE / f"discord_groups{tag}.json"

    def _label(self) -> str:
        return winapi.build_of(self._build).label

    # ================================================================ public API
    def on_incoming(self, cb: IncomingCb) -> None:
        self._callbacks.append(cb)

    @property
    def status(self) -> dict:
        w = self._worker
        return {
            "mode": self._mode,
            "running": bool(w and w.is_alive() and self._client_alive()),
            "logged_in": self._logged_in,
            "desktop": winapi.DESKTOP_NAME if self._mode in ("hidden", "starting") else
                       ("Default" if self._mode == "visible" else None),
            "last_error": self._last_error,
            "pid": self._pid,
            "version": self._version,
            "build": self._build,
            "build_label": self._label(),
            "own_client": self._own_client,
            "account": self._account,
            "current_channel": self._channel,
            "unread": self._unread,
            "watching": sorted(self._watch_names()) if not self._watch_all() else "all",
            "last_poll": self._last_poll,
            "poll_ms": self._poll_ms,
            "sends_last_hour": self._sends_last_hour(),
            "favorite_gifs": dict(self._fav_state),
            "last_send_status": self.last_send_status,
        }

    async def recent_messages(self, friend: str, limit: int = 30) -> list[dict]:
        if not self._usable():
            return []

        self._note_dm_activity()

        def job(ui: DiscordUI):
            msgs = ui.read(friend, limit)
            self._resolve_media(ui, msgs)
            if ui.last_error and not msgs:
                self._note_error(ui.last_error)
            if msgs:
                key = norm(friend if is_group(friend) else (ui.current_dm() or friend))
                self._seen[key] = max(self._seen.get(key, 0), max(int(m["id"]) for m in msgs if m["id"]))
                self._active_until = time.monotonic() + float(_cfg(self.core, "bridge_park_after_s", 120.0))
            return msgs

        try:
            return await self._call(job, timeout=45)
        except Exception as e:
            self._note_error(f"recent_messages: {e!r}")
            return []

    def _send_cap(self) -> int:
        """bridge_max_sends_per_hour; 0 (default) = unlimited."""
        try:
            return max(0, int(_cfg(self.core, "bridge_max_sends_per_hour", 0) or 0))
        except (TypeError, ValueError):
            return 0

    async def read_messages(self, friend: str, limit: int = 30, media: bool = True,
                            include_me: bool = False) -> list[dict]:
        """Like recent_messages() but with explicit media options (include_me resolves the
        account's own media too - for diagnostics). Writes data/logs/discord_media_debug.*"""
        if not self._usable():
            return []
        holder: dict = {}

        def job(ui: DiscordUI):
            msgs = ui.read(friend, limit)
            if media and msgs:
                self._resolve_media(ui, msgs, include_me=include_me)
                holder["debug"] = ui.last_media_debug
            if ui.last_error and not msgs:
                self._note_error(ui.last_error)
            if msgs:
                self._active_until = time.monotonic() + float(_cfg(self.core, "bridge_park_after_s", 120.0))
            return msgs
        try:
            msgs = await self._call(job, timeout=60)
        except Exception as e:
            self._note_error(f"read: {e!r}")
            return []
        if holder.get("debug"):
            await self._save_debug(self.media_debug_path, "media resolution", holder["debug"])
        return msgs

    def outgoing(self, friend: str, text: str) -> str:
        """`text` as it would reach this friend, with their DM's prefix. The one place a prefix
        is added: everything Connor sends comes through send() or send_image()."""
        return apply_prefix(chat_prefix(_cfg(self.core, "friends", []), _cfg(self.core, "groups", []), friend), text)

    def known_groups(self) -> list[dict]:
        """Group DMs set up in settings or seen in the DM list: {id, name, configured}. The list's
        name wins, because a group can be renamed. Being here doesn't mean it's read."""
        out = {str(g.id): {"id": str(g.id), "name": str(g.name or ""), "configured": True}
               for g in _cfg(self.core, "groups", []) or []}
        for cid, name in list(self._groups_seen.items()):
            out.setdefault(cid, {"id": cid, "name": "", "configured": False})["name"] = name
        return list(out.values())

    def _read_groups(self) -> dict[str, str]:
        if self.groups_path is None:
            return {}
        try:
            d = json.loads(self.groups_path.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _note_groups(self, entries: list) -> None:
        """Worker thread: remember the groups the DM list shows, so they're listed with the client
        off too. Only what's rendered is seen, so nothing is dropped for being out of view."""
        fresh = {e.channel: e.display for e in entries if e.group and e.channel}
        if all(self._groups_seen.get(k) == v for k, v in fresh.items()):
            return
        self._groups_seen.update(fresh)
        if self.groups_path is not None:
            try:
                self.groups_path.parent.mkdir(parents=True, exist_ok=True)
                self.groups_path.write_text(json.dumps(self._groups_seen, ensure_ascii=False), encoding="utf-8")
            except OSError as e:
                log.warning("couldn't write %s: %s", self.groups_path, e)
        loop = getattr(self.hub, "loop", None)
        if loop is not None:
            asyncio.run_coroutine_threadsafe(self.hub.emit("discord_bridge.groups", {"groups": self.known_groups()}), loop)

    async def send(self, friend: str, text: str, reply_to: str | None = None) -> bool:
        """Send one single-line message (a GIF = its URL as the text), as a reply to message id
        `reply_to` if given. A reply that can't be set up goes out as a normal message:
        `last_reply` = {wanted, opened, verified, why} says what happened. False + last_error
        on failure."""
        self.last_reply = {}
        text = self.outgoing(friend, text)

        def run(ui: DiscordUI) -> bool:
            ok = ui.send(friend, text, reply_to=reply_to)
            self.last_reply = dict(ui.last_reply)
            return ok
        return await self._paced_send("send", friend, run)

    async def send_favorite_gif(self, friend: str, slug: str) -> bool:
        """Send one of the account's favorite GIFs (slug from favorite_gifs()) by picking it
        in the hidden client's GIF picker. Same pacing / hourly cap as send()."""
        cached, _ts = self._read_gif_cache()
        target, hint = self._resolve_favorite(cached or self._read_partial()[0], slug)
        return await self._paced_send("send_favorite_gif", friend,
                                      lambda ui: ui.send_favorite_gif(friend, target, hint_pct=hint), timeout=240)

    async def send_image(self, friend: str, path: str, caption: str = "") -> bool:
        """Send an image file (+ optional caption) to `friend`'s DM through the hidden client:
        clipboard paste (user's clipboard restored) or the native upload dialog. Same pacing /
        hourly cap as send(). On failure: last_error + UIA dump/screenshot in
        data/logs/discord_send_image_debug.*"""
        holder: dict = {}
        caption = self.outgoing(friend, caption)

        def run(ui: DiscordUI) -> bool:
            ok = ui.send_image(friend, path, caption)
            holder["err"], holder["debug"] = ui.last_error, ui.last_debug
            return ok
        ok = await self._paced_send("send_image", friend, run, timeout=120)
        if not ok and holder:
            await self._save_debug(self.image_debug_path, holder.get("err", ""), holder.get("debug", ""))
        return ok

    @staticmethod
    def _resolve_favorite(cached: list[dict], slug: str) -> tuple[str, float | None]:
        """slug/title (exact, then fuzzy >= 0.8) -> (exact slug, recorded scroll %) from the cache."""
        import difflib
        s = (slug or "").strip()
        low = s.lower()
        for g in cached:
            if g.get("slug") and (g["slug"].lower() == low or (g.get("title") or "").lower() == low):
                return g["slug"], g.get("pct")
        best, score = None, 0.0
        for g in cached:
            for c in (g.get("slug") or "", g.get("title") or ""):
                r = difflib.SequenceMatcher(None, norm(s), norm(c)).ratio() if c else 0.0
                if r > score:
                    best, score = g, r
        if best is not None and score >= 0.8 and best.get("slug"):
            return best["slug"], best.get("pct")
        return s, None

    async def _paced_send(self, what: str, friend: str, fn: Callable[[DiscordUI], bool],
                          timeout: float = 90) -> bool:
        """Runs one send on the worker. Sets `last_send_status`: confirmed (seen in the chat),
        unconfirmed (it left the message box but wasn't seen - returned as True, never False,
        so callers don't retry into a duplicate) or failed (nothing was sent)."""
        self.last_send_status = "failed"
        if not self.ready():
            # starting / restarting (show->hide, crash relaunch) or briefly stopped with the
            # setting on: wait for it instead of failing (persona drafts used to fail with
            # "bridge not running hidden (mode=stopped)" during a restart)
            st = await self.ensure_ready()
            if st != "ready":
                self._note_error(f"{what} to {friend!r}: {self.not_ready_text(st)}")
                return False
        if not self._usable():
            return False
        self._note_dm_activity()
        cap = self._send_cap()
        if cap and self._sends_last_hour() >= cap:
            self._note_error(f"bridge hourly send limit reached ({cap}/h, settings.modules.discord."
                             "bridge_max_sends_per_hour; 0 = unlimited)")
            return False
        gap = 4.0 - (time.monotonic() - self._last_send)
        if gap > 0:
            await asyncio.sleep(gap)

        def job(ui: DiscordUI) -> bool:
            ok = fn(ui)
            st = getattr(ui, "last_send_status", "") or ("confirmed" if ok else "failed")
            self.last_send_status = st if ok or st == "failed" else "failed"
            if not ok:
                self._note_error(f"{what} to {friend!r}: {ui.last_error}")
            elif self.last_send_status == "unconfirmed":
                self._note_error(f"{what} to {friend!r}: sent but unconfirmed ({ui.last_error})")
            self._active_until = time.monotonic() + float(_cfg(self.core, "bridge_park_after_s", 120.0))
            return ok

        try:
            ok = bool(await self._call(job, timeout=timeout))
        except Exception as e:
            self._note_error(f"{what}: {e!r}")
            ok = False
        self._last_send = time.monotonic()
        if ok:
            self._sends.append(time.time())
        return ok

    async def favorite_gifs(self, refresh: bool = False) -> list[dict]:
        """The account's favorited GIFs [{slug, title, url, pct}] read from the hidden client's
        GIF picker (Favorites). `url` is None when UIA doesn't expose it (live: never) - send
        them with send_favorite_gif(friend, slug); `pct` = scroll position in the grid.
        Cached in data/cache/discord_favorite_gifs.json for 6 h. Reading thousands of
        favorites takes minutes, so it runs in chunks (the worker polls in between):
        refresh=True waits for a full re-read; otherwise a stale/missing cache is refreshed in
        the background and the cached list (maybe []) is returned right away.
        On failure: last_error is set and the (stale) cache or [] is returned."""
        cached, ts = self._read_gif_cache()
        if refresh:
            return await self._refresh_favorites() if self._usable() else (cached or self._read_partial()[0])
        self._maybe_refresh_favorites(ts)
        return cached or self._read_partial()[0]

    def _note_dm_activity(self) -> None:
        self._last_dm_activity = time.monotonic()

    def _fav_refresh_due(self, cache_ts: float) -> bool:
        """Background re-read: at most daily (counting failed attempts) - or, while a read is
        unfinished (partial progress on disk), resumed every FAV_RETRY_S; never while a DM
        conversation is active (last 10 min), never twice at once."""
        if self._fav_task is not None and not self._fav_task.done():
            return False
        if self._gif_lock.locked():
            return False
        unfinished = bool(self._read_partial()[0])
        gap = FAV_RETRY_S if unfinished else FAV_REFRESH_EVERY_S
        last = self._fav_last_attempt if unfinished else max(cache_ts, self._fav_last_attempt)
        if time.time() - last < gap:
            return False
        if self._last_dm_activity and time.monotonic() - self._last_dm_activity < FAV_IDLE_S:
            return False
        return self._mode == "hidden" and bool(self._logged_in) and bool(self._worker and self._worker.is_alive())

    def _maybe_refresh_favorites(self, cache_ts: float | None = None) -> bool:
        if cache_ts is None:
            cache_ts = self._read_gif_cache()[1]
        if not self._fav_refresh_due(cache_ts):
            return False
        self._fav_task = asyncio.get_running_loop().create_task(self._safe(self._refresh_favorites()))
        return True

    async def _fav_maintenance(self) -> None:
        while True:
            await asyncio.sleep(FAV_CHECK_S)
            try:
                self._maybe_refresh_favorites()
            except Exception:
                log.exception("favorite GIF maintenance failed")

    async def _refresh_favorites(self) -> list[dict]:
        """Chunked read of the whole Favorites grid. Progress (entries + scroll %) is saved to
        `gif_partial_path` after every chunk, so an error, a stop or a core restart resumes
        where it left off instead of starting over. A chunk that fails is retried once (the
        picker sometimes needs a second go); a second failure stops the read, keeps the
        partial file and saves a UIA dump + screenshot for diagnosis."""
        cached, _ = self._read_gif_cache()
        self._fav_last_attempt = time.time()
        t0 = time.monotonic()

        def job(start: float):
            def run(ui: DiscordUI):
                gifs = ui.favorite_gifs(start_pct=start, budget_s=FAV_CHUNK_S)
                return gifs, ui.fav_resume, ui.last_error, ui.last_debug
            return run

        async with self._gif_lock:
            part, pct, started = self._read_partial()
            acc: dict[str, dict] = {self._gif_key(g): g for g in part}
            if not part:
                pct, started = 0.0, time.time()
            else:
                log.info("resuming favorite GIF read at %.2f %% (%d already read)", pct, len(acc))
            err, debug, done, failures = "", "", False, 0
            self._fav_state = {"refreshing": True, "progress_pct": round(pct, 2), "read": len(acc)}
            try:
                for _chunk in range(1000):
                    try:
                        gifs, resume, err, debug = await self._call(job(pct), timeout=FAV_CHUNK_S + 90)
                    except Exception as e:
                        gifs, resume, err, debug = [], pct, repr(e), ""
                    for g in gifs or []:
                        acc.setdefault(self._gif_key(g), g)
                    if not gifs and err:                       # this chunk failed
                        failures += 1
                        if failures >= 2:
                            break
                        await asyncio.sleep(1.0)
                        continue
                    failures, err = 0, ""
                    if resume is None:
                        done = True
                        break
                    if resume <= pct + 1e-6:                   # no progress: treat as the end
                        done = True
                        break
                    pct = resume
                    self._write_partial(list(acc.values()), pct, started)
                    self._fav_state.update(progress_pct=round(pct, 2), read=len(acc))
                    await asyncio.sleep(0.05)
            finally:
                if acc and not done:
                    self._write_partial(list(acc.values()), pct, started)
                self._fav_state = {"refreshing": False, "progress_pct": 100.0 if done else round(pct, 2),
                                   "read": len(acc)}
        self._fav_state["seconds"] = round(time.monotonic() - t0, 1)
        if done and acc:
            gifs = sorted(acc.values(), key=lambda g: g.get("pct") or 0.0)
            self._write_gif_cache(gifs)
            self._clear_partial()
            log.info("read %d favorite GIFs in %.0f s", len(gifs), time.monotonic() - t0)
            return self._read_gif_cache()[0]
        self._note_error(f"favorite_gifs: {err or 'nothing read'}"
                         + (f" (partial: {len(acc)} read, resumes at {pct:.2f} %)" if acc else ""))
        await self._save_failure(err, debug)
        return cached or sorted(acc.values(), key=lambda g: g.get("pct") or 0.0)

    @staticmethod
    def _gif_key(g: dict) -> str:
        return (g.get("url") or g.get("slug") or "").lower()

    def _read_partial(self) -> tuple[list[dict], float, float]:
        """(entries, resume %, started) of an unfinished read; stale ones (> 2 days) ignored."""
        try:
            d = json.loads(self.gif_partial_path.read_text(encoding="utf-8"))
            started = float(d.get("started") or 0)
            if time.time() - started > FAV_PARTIAL_MAX_AGE_S:
                return [], 0.0, 0.0
            gifs = [g for g in d.get("gifs", []) if isinstance(g, dict) and (g.get("slug") or g.get("url"))]
            return gifs, float(d.get("pct") or 0.0), started
        except Exception:
            return [], 0.0, 0.0

    def _write_partial(self, gifs: list[dict], pct: float, started: float) -> None:
        try:
            p = self.gif_partial_path
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"started": started, "updated": time.time(), "pct": pct,
                                       "gifs": gifs}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except Exception as e:
            log.warning("couldn't write %s: %s", self.gif_partial_path, e)

    def _clear_partial(self) -> None:
        try:
            self.gif_partial_path.unlink(missing_ok=True)
        except OSError:
            pass

    async def _save_failure(self, err: str, debug: str) -> None:
        """UIA dump + screenshot of the hidden window next to it (data/logs/discord_gif_picker_debug.*)."""
        await self._save_debug(self.gif_debug_path, err, debug)

    async def _save_debug(self, txt_path, err: str, debug: str) -> None:
        if txt_path is None:
            return
        try:
            txt_path.parent.mkdir(parents=True, exist_ok=True)
            txt_path.write_text(f"{err}\n\n{debug or '(no UIA dump)'}\n", encoding="utf-8")
        except OSError:
            pass
        try:
            await asyncio.to_thread(self._capture, txt_path.with_suffix(".png"))
        except Exception:
            log.debug("failure screenshot failed", exc_info=True)

    # ---------------------------------------------------------------- screenshot (read-only)
    def _bridge_hwnd(self) -> tuple[int | None, str]:
        hwnds = self.desktop.windows() if self._mode in ("hidden", "starting", "error") else winapi.top_level_windows()
        h = winapi.find_main_window(hwnds, self._build)
        if not h:
            return None, ""
        try:
            import win32gui
            return h, win32gui.GetWindowText(h)
        except Exception:
            return h, ""

    def _capture(self, out) -> tuple[bool, str]:
        """PrintWindow of the bridge's Discord window -> PNG. Read-only, any thread."""
        if self._launcher is not None or self._make_backend is not None:
            return False, ""                      # fake backend (tests): never touch real desktops
        h, title = self._bridge_hwnd()
        if not h:
            return False, ""
        return winapi.capture_window(h, out), title

    async def screenshot(self) -> Path | None:
        """What the bridge's Discord window shows right now (PrintWindow, read-only) ->
        data/shots/bridge.png. None if there's no window (title in `last_shot_title`)."""
        ok, title = await asyncio.to_thread(self._capture, self.shot_path)
        self.last_shot_title = title
        return self.shot_path if ok else None

    def _read_gif_cache(self) -> tuple[list[dict], float]:
        try:
            d = json.loads(self.gif_cache_path.read_text(encoding="utf-8"))
            gifs = [{"slug": str(g.get("slug") or ""), "title": str(g.get("title") or ""),
                     "url": str(g["url"]) if g.get("url") else None, "pct": float(g.get("pct") or 0.0)}
                    for g in d.get("gifs", []) if isinstance(g, dict) and (g.get("slug") or g.get("url"))]
            return gifs, float(d.get("ts") or 0)
        except Exception:
            return [], 0.0

    def _write_gif_cache(self, gifs: list[dict]) -> None:
        try:
            p = self.gif_cache_path
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"ts": time.time(), "gifs": gifs}, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(p)
        except Exception as e:
            log.warning("couldn't write %s: %s", self.gif_cache_path, e)

    # ================================================================ lifecycle
    async def start(self) -> None:          # service lifecycle (core start)
        loop = asyncio.get_running_loop()
        self._bridge_setting = _cfg(self.core, "bridge", "off")
        self._build_setting = _chosen_build(self.core)
        if self._bridge_setting == "background":
            loop.create_task(self._safe(self.start_bridge()))
        self._fav_tick = loop.create_task(self._fav_maintenance())   # daily idle-time favorites re-read

        # Follow the setting live: switching it on/off in the UI starts/stops the client.
        def on_settings(_s, changed: set[str]) -> None:
            if "modules" not in changed:
                return
            new, build = _cfg(self.core, "bridge", "off"), _chosen_build(self.core)
            if build != self._build_setting:
                self._build_setting, self._bridge_setting = build, new
                asyncio.run_coroutine_threadsafe(self._safe(self._switch_build()), loop)
                return
            if new == self._bridge_setting:
                return
            self._bridge_setting = new
            coro = self.start_bridge() if new == "background" else self.stop_bridge()
            asyncio.run_coroutine_threadsafe(self._safe(coro), loop)
        hook = getattr(self.core.settings, "on_change", None)
        if hook:
            hook(on_settings)

    async def stop(self) -> None:           # service lifecycle (core stop)
        for t in (self._fav_tick, self._fav_task):
            if t is not None and not t.done():
                t.cancel()
        await self.stop_bridge(close_client=not bool(_cfg(self.core, "bridge_keep_running", False)))

    def _follow_setting(self) -> None:
        """Take up the chosen build, only while nothing of this bridge runs: the client running
        now is what later closes have to close. What's known about the old one goes with it."""
        want = _chosen_build(self.core)
        if want == self._build or self._mode not in ("stopped", "error"):
            return
        self._build = want
        self._shown = False
        self._logged_in, self._account, self._version, self._pid = None, {}, "", None
        self._channel, self._unread, self._own_client = None, [], ""
        self._seen.clear()
        self._relaunches.clear()
        self._fav_state = {"refreshing": False, "progress_pct": 0.0, "read": 0}
        self._point_caches()
        self._groups_seen = self._read_groups()

    async def _switch_build(self) -> None:
        """The build setting changed: close the old client, then run the new one as any start does:
        now with the setting on, because reading DMs needs it, otherwise at the next send."""
        if _chosen_build(self.core) == self._build:
            return                                 # went back, or an earlier switch already got there
        t = self._fav_task
        if t is not None and not t.done():         # a read in progress writes to the old build's files
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        await self.stop_bridge()
        async with self._lock:
            self._follow_setting()
        await self._emit_status()
        if _cfg(self.core, "bridge", "off") == "background":
            await self.start_bridge()

    async def start_bridge(self, takeover: bool = True) -> dict:
        """`takeover` closes a client of this bridge that can't be attached to. The user's own
        client is never closed, whatever it says (_is_users_client)."""
        async with self._lock:
            if self._mode == "hidden" and self._worker and self._worker.is_alive():
                return self.status
            self._follow_setting()
            self._mode = "starting"
            self._last_error, self._own_client = "", ""
            try:
                await asyncio.to_thread(self._ensure_client_hidden, takeover)
                await self._start_worker(hidden=True)
                ok = await self._call(lambda ui: ui._wait(lambda: ui.b.window() is not None, READY_TIMEOUT_S, 1.0),
                                      timeout=READY_TIMEOUT_S + 10)
                if not ok:
                    raise RuntimeError(f"{self._label()} window didn't appear on the bridge desktop")
                self._mode = "hidden"
                await self._call(self._prepare, timeout=30)
            except OwnClientOpen as e:
                await self._stop_worker()
                self._refuse(str(e))
            except Exception as e:
                self._mode = "error"
                self._note_error(f"start: {e}")
                log.warning("discord bridge start failed: %s", e)
            await self._emit_status()
            return self.status

    async def stop_bridge(self, close_client: bool = True) -> dict:
        async with self._lock:
            await self._stop_worker()
            if close_client and self._mode in ("hidden", "visible", "starting", "error"):
                await asyncio.to_thread(self._kill_client)
            self._mode = "stopped"
            self._own_client = ""
            await self._emit_status()
            return self.status

    async def show(self) -> dict:
        """Relaunch the client on the user's visible desktop (log in / inspect)."""
        async with self._lock:
            self._follow_setting()
            self._own_client = ""
            try:
                await asyncio.to_thread(self._refuse_own_client)
            except OwnClientOpen as e:
                await self._stop_worker()
                self._refuse(str(e))
                await self._emit_status()
                return self.status
            await self._stop_worker()
            try:
                await asyncio.to_thread(self._kill_client)
                await asyncio.to_thread(self._launch, None)
                self._shown = True
                self._mode = "visible"
                await self._start_worker(hidden=False)
            except Exception as e:
                self._mode = "error"
                self._note_error(f"show: {e}")
            await self._emit_status()
            return self.status

    async def hide(self) -> dict:
        async with self._lock:
            if self._mode == "hidden" and self._worker and self._worker.is_alive():
                return self.status                 # already hidden: don't restart Discord again
            await self._stop_worker()
            self._mode = "stopped"
            try:
                await asyncio.to_thread(self._kill_client)
            except Exception as e:
                self._note_error(f"hide: {e}")
        return await self.start_bridge(takeover=True)

    # ================================================================ readiness
    def ready(self) -> bool:
        """Hidden, worker alive, the client running and logged in: sends can go out."""
        w = self._worker
        return (self._mode == "hidden" and bool(w and w.is_alive()) and bool(self._logged_in)
                and self._client_alive())

    def readiness(self) -> str:
        """ready | starting | not_logged_in | visible | off (setting off and not running) | stopped | error"""
        if self.ready():
            return "ready"
        if self._lock.locked() or self._mode == "starting":
            return "starting"
        if self._mode == "hidden":
            return "not_logged_in" if self._logged_in is False else "starting"
        if self._mode == "visible":
            return "visible"
        if _cfg(self.core, "bridge", "off") != "background" and self._mode in ("stopped", "error"):
            return "off"
        return self._mode

    async def ensure_ready(self, start: bool | None = None, timeout: float = READY_WAIT_S) -> str:
        """Wait (bounded) until sends can go out. Starts the client when it isn't running and
        either `start` is True or the setting is "background" (start=None) - a restart or a
        crash in the background setting is waited out instead of failing the send. Never
        changes the saved setting. Returns the final `readiness()`."""
        st = self.readiness()
        if st in ("ready", "visible", "not_logged_in"):
            return st
        if st in ("off", "stopped", "error"):
            want = start if start is not None else (_cfg(self.core, "bridge", "off") == "background")
            if not want:
                return st
            log.info("discord bridge: starting the background client for a send (was %s)", st)
            if self._start_task is None or self._start_task.done():
                self._start_task = asyncio.get_running_loop().create_task(self._safe(self.start_bridge()))
            await asyncio.sleep(0.05)                 # let it take the lock / switch to "starting"
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.readiness()
            if st in ("ready", "not_logged_in"):  # not_logged_in: _prepare already waited 25 s
                return st
            if st in ("visible", "off", "error", "stopped") and not self._lock.locked():
                return st
            await asyncio.sleep(0.5)
        return self.readiness()

    NOT_READY_TEXT = {
        "off": "Background Discord is off - nothing was sent.",
        "visible": "Background Discord is shown on your desktop (read-only) - press Hide in the Discord tab "
                   "to let it send. Nothing was sent.",
        "not_logged_in": "Background Discord isn't logged in - log in via the Discord tab's Show button, "
                         "then Hide. Nothing was sent.",
    }

    def not_ready_text(self, st: str) -> str:
        return self.NOT_READY_TEXT.get(st, f"Background Discord didn't become ready ({st}): "
                                           f"{self._last_error or 'no details'}. Nothing was sent.")

    # ================================================================ internals (any thread)
    def _usable(self) -> bool:
        if self._mode != "hidden" or not (self._worker and self._worker.is_alive()):
            self._note_error(f"bridge not running hidden (mode={self._mode})")
            return False
        return True

    def _note_error(self, msg: str) -> None:
        if msg and msg != self._last_error:
            log.info("discord bridge: %s", msg)
        self._last_error = msg

    _TRANSIENT = ("Discord window not found", "UI Automation snapshot failed", "poll:")

    def _clear_transient_error(self) -> None:
        if self._last_error.startswith(self._TRANSIENT):
            self._last_error = ""

    def _watch_all(self) -> bool:
        return bool(_cfg(self.core, "bridge_watch_all", False))

    def _watch_names(self) -> set[str]:
        out = set()
        for f in _cfg(self.core, "friends", []) or []:
            name = getattr(f, "name", None) or (f.get("name") if isinstance(f, dict) else None)
            if name:
                out.add(norm(name))
        return out

    def _watched_groups(self) -> set[str]:
        """Only groups set up in settings are opened by a poll, as with friends: opening a chat
        marks it read on all the owner's devices. `bridge_watch_all` is about DMs and leaves them out."""
        return {str(g.id) for g in _cfg(self.core, "groups", []) or []}

    def _sends_last_hour(self) -> int:
        cut = time.time() - 3600
        while self._sends and self._sends[0] < cut:
            self._sends.popleft()
        return len(self._sends)

    def _flags(self) -> list[str]:
        extra = [str(f) for f in (_cfg(self.core, "bridge_extra_flags", []) or [])]
        return BASE_FLAGS + [f for f in extra if f not in BASE_FLAGS]

    def _client_alive(self) -> bool:
        if self._launcher is not None:
            return True
        p = winapi.main_process(self._build)
        self._pid = p.pid if p else None
        return p is not None

    def _launch(self, desktop: str | None) -> None:
        if self._launcher is not None:
            self._launcher(desktop, self._flags())
            return
        exe = winapi.latest_app_exe(self._build)
        if exe is None:
            raise RuntimeError(f"{self._label()} is not installed: get it from discord.com")
        if desktop:
            self.desktop.open()
        self._version = exe.parent.name
        self._pid = winapi.launch(exe, self._flags(), desktop)
        log.info("launched %s %s pid %s on %s", self._label(), self._version, self._pid, desktop or "Default")

    @staticmethod
    def _has_bridge_flags(p) -> bool:
        try:
            return all(f in p.cmdline() for f in BASE_FLAGS)
        except Exception:
            return False

    def _on_hidden_desktop(self, build: str) -> bool:
        try:
            return winapi.has_window(self.desktop.windows(), build)
        except Exception:
            return False

    def _is_users_client(self, p, build: str | None = None) -> bool:
        """Is this running main process the user's own client? It is, unless something says it's
        this bridge's: the accessibility flag only the bridge starts it with, a window on the hidden
        desktop, or the bridge having put it on screen itself (Show: Discord can restart itself
        there without the flag). When in doubt it's the user's: it's left alone and the status says so."""
        build = build or self._build
        if build == self._build and self._shown:
            return False
        return not self._has_bridge_flags(p) and not self._on_hidden_desktop(build)

    def _own_text(self) -> str:
        return f"{self._label()} is open as your own client: pick another build for the background client"

    def _refuse_own_client(self) -> None:
        if self._launcher is None:
            p = winapi.main_process(self._build)
            if p is not None and self._is_users_client(p):
                raise OwnClientOpen(self._own_text())

    def _refuse(self, text: str) -> None:
        self._mode = "error"
        self._own_client = text
        self._note_error(text)
        log.warning("discord bridge: %s", text)

    def builds(self) -> dict:
        """For the picker: every build, whether it's installed, and whether it's open right now as
        the user's own client. Only looks; a fake client (tests) means no real processes to look at."""
        out = winapi.installed_builds()
        for b in out:
            p = winapi.main_process(b["id"]) if b["installed"] and self._launcher is None else None
            b["own"] = p is not None and self._is_users_client(p, b["id"])
        return {"builds": out, "selected": _chosen_build(self.core), "active": self._build}

    def _kill_client(self) -> None:
        if self._launcher is not None:
            return
        p = winapi.main_process(self._build)
        if p is not None and self._is_users_client(p):
            log.info("left %s running: it's the user's own client", self._label())
            return
        n = winapi.kill_build(self._build)
        if n:
            log.info("closed %d %s processes", n, self._label())
        self._pid = None
        self._shown = False

    def _close_other_builds_on_hidden_desktop(self) -> None:
        """Only this bridge starts clients on that desktop. One of another build is left over from
        before a switch (bridge_keep_running, or a stop that kept it), and would sit there unseen."""
        for other in winapi.BUILDS:
            if other != self._build and self._on_hidden_desktop(other):
                n = winapi.kill_build(other)
                log.info("closed %d processes of the previous background client (%s)", n, winapi.build_of(other).label)

    def _ensure_client_hidden(self, takeover: bool) -> None:
        """Attach to the build's client already on our desktop with accessibility on, else
        (re)launch. Refuses, before anything is closed, when it's the user's own client."""
        if self._launcher is not None:
            self._launch(winapi.DESKTOP_NAME)
            return
        self._refuse_own_client()
        self._close_other_builds_on_hidden_desktop()
        p = winapi.main_process(self._build)
        if p is not None:
            flags_ok = self._has_bridge_flags(p)
            on_ours = winapi.find_main_window(self.desktop.windows(), self._build) is not None
            if flags_ok and on_ours:
                self._pid = p.pid
                try:
                    self._version = __import__("pathlib").Path(p.exe()).parent.name
                except Exception:
                    pass
                return
            if not takeover:
                raise RuntimeError(f"{self._label()} is already running outside the bridge (pass takeover=true)")
            self._kill_client()
            time.sleep(1.0)
        self._launch(winapi.DESKTOP_NAME)

    def _opened_as_own(self) -> bool:
        """Running while the bridge's window is gone: the user's own only with a window on their
        desktop. Discord restarting itself after an update has no window for a moment, anywhere."""
        p = winapi.main_process(self._build)
        return (p is not None and self._is_users_client(p)
                and winapi.has_window(winapi.default_desktop_windows(), self._build))

    def _maybe_relaunch(self) -> None:
        """Worker thread: Discord vanished (crash/update) -> relaunch, rate limited."""
        if self._mode != "hidden":
            return
        if self._launcher is None and self._opened_as_own():
            self._refuse(self._own_text())         # opened by hand after ours went: it stays theirs
            return
        if self._client_alive():
            return
        now = time.monotonic()
        while self._relaunches and now - self._relaunches[0] > 600:
            self._relaunches.popleft()
        if len(self._relaunches) >= MAX_RELAUNCHES:
            self._note_error(f"{self._label()} keeps exiting; not relaunching (use discord_bridge.start)")
            return
        self._relaunches.append(now)
        try:
            self._launch(winapi.DESKTOP_NAME)
        except Exception as e:
            self._note_error(f"relaunch failed: {e}")

    async def _start_worker(self, hidden: bool) -> None:
        await self._stop_worker()                  # never two: a failed start can leave one running
        w = _Worker(self, hidden, self._make_backend)
        self._worker = w
        w.start()
        await asyncio.to_thread(w.ready.wait, 30)
        if w.error:
            raise RuntimeError(w.error)

    async def _stop_worker(self) -> None:
        w, self._worker = self._worker, None
        if w and w.is_alive():
            w.shutdown()
            await asyncio.to_thread(w.join, 5)

    async def _call(self, fn: Callable[[DiscordUI], Any], timeout: float) -> Any:
        w = self._worker
        if w is None or not w.is_alive():
            raise RuntimeError("bridge worker not running")
        return await asyncio.wait_for(asyncio.wrap_future(w.submit(fn)), timeout)

    async def _safe(self, coro) -> None:
        try:
            await coro
        except Exception:
            log.exception("discord bridge task failed")

    async def _emit_status(self) -> None:
        try:
            await self.hub.emit("discord_bridge.status", self.status)
        except Exception:
            pass

    # ================================================================ worker-thread logic
    def _prepare(self, ui: DiscordUI) -> None:
        """After attach: wait for the UI to load (account panel = logged in), then
        park on the Friends page."""
        def loaded() -> bool:
            ui.root()
            return ui.me is not None
        ui._wait(loaded, 25.0, 1.0)
        self._clear_transient_error()
        self._logged_in = ui.me is not None
        if ui.me:
            self._account = {"display": ui.me.display, "username": ui.me.username}
        try:
            if self._logged_in and (ui.current_dm() or message_list(ui.root()) is not None):
                ui.go_home()                     # the second: a group left open, which has no @ title
        except NotReady:
            pass

    def _poll(self, ui: DiscordUI) -> None:
        t0 = time.perf_counter()
        root = ui.root()
        self._clear_transient_error()
        self._logged_in = ui.me is not None
        self._last_poll = time.time()
        if ui.me:
            self._account = {"display": ui.me.display, "username": ui.me.username}
        if self._mode != "hidden" or not self._logged_in:
            self._poll_ms = int((time.perf_counter() - t0) * 1000)
            return
        cur = ui.current_key()
        self._channel = cur
        entries = dm_entries(root)
        self._note_groups(entries)
        by_display = {norm(e.display): e for e in entries if not e.group}
        group_names = {norm(e.display) for e in entries if e.group}
        unread: dict[str, int] = {}
        for name, n in unread_strip(root):
            unread[name] = max(unread.get(name, 0), n)
        for e in entries:
            if e.unread and not e.group:
                unread.setdefault(e.display, 1)
        self._unread = [{"name": k, "count": v} for k, v in unread.items()]

        # 1) the chat that's open right now
        if cur is not None:
            self._collect(ui, cur, parse_messages(root, ui.me), unread_hint=0)
        # 2) unread DMs from watched friends
        watch, all_ = self._watch_names(), self._watch_all()
        for name, n in unread.items():
            if cur is not None and norm(name) == norm(cur):
                continue
            e = by_display.get(norm(name))
            if e is None and norm(name) in group_names:
                continue                    # a group in the unread strip: step 3 decides
            names = {norm(name)} | ({norm(e.username)} if e and e.username else set())
            if not all_ and not (names & watch):
                continue                    # leave other people's DMs unread for the user
            disp = ui.open_dm(e.display if e else name)
            if disp is None:
                continue
            ui.b.sleep(0.4)
            self._collect(ui, disp, parse_messages(ui.root(), ui.me), unread_hint=n)
            self._active_until = time.monotonic() + float(_cfg(self.core, "bridge_park_after_s", 120.0))
            self._channel = disp
        # 3) unread groups that are set up (the others stay unread for the user)
        groups = self._watched_groups()
        for e in entries:
            key = group_key(e.channel)
            if not (e.group and e.unread and e.channel in groups) or key == cur:
                continue
            if ui.open_dm(key) is None:
                continue
            ui.b.sleep(0.4)
            self._collect(ui, key, parse_messages(ui.root(), ui.me), unread_hint=unread.get(e.display, 1))
            self._active_until = time.monotonic() + float(_cfg(self.core, "bridge_park_after_s", 120.0))
            self._channel = key
        # 4) park on Friends when idle so later messages stay unread (and show up as unread)
        if self._channel is not None and time.monotonic() > self._active_until:
            if ui.go_home():
                self._channel = None
        self._poll_ms = int((time.perf_counter() - t0) * 1000)

    def _collect(self, ui: DiscordUI, display: str, msgs: list[dict], unread_hint: int) -> None:
        key = norm(display)
        msgs = [m for m in msgs if not m.get("sending")]      # its id isn't the one it will keep
        ids = [int(m["id"]) for m in msgs if m.get("id")]
        if not ids:
            return
        base = self._seen.get(key)
        group = is_group(display)
        if base is None:
            if unread_hint <= 0:
                self._seen[key] = max(ids)          # first look at an open DM: baseline only
                return
            fresh = [m for m in msgs if m["author"] == "them"][-min(unread_hint, 10):]
        else:
            # a group reports the owner's lines too, written elsewhere: the persona stands down for them
            fresh = [m for m in msgs if (group or m["author"] == "them") and int(m["id"]) > base]
        self._seen[key] = max(ids + [base or 0])
        if fresh:
            self._active_until = time.monotonic() + float(_cfg(self.core, "bridge_park_after_s", 120.0))
            self._resolve_media(ui, msgs, ids={str(m["id"]) for m in fresh})
        friend = self._friend_name(display)
        for m in fresh:
            self._dispatch(friend, m)

    def _resolve_media(self, ui: DiscordUI, msgs: list[dict], ids: set[str] | None = None,
                       include_me: bool = False) -> None:
        """Worker thread: url/path for the newest friend media (bounded, cached; never raises)."""
        try:
            ui.resolve_media(msgs, include_me=include_me, ids=ids,
                             max_items=MEDIA_MAX_ITEMS, budget_s=MEDIA_BUDGET_S)
        except NotReady:
            pass
        except Exception:
            log.exception("resolving incoming media failed")

    def _friend_name(self, display: str) -> str:
        if is_group(display):
            return display
        for f in _cfg(self.core, "friends", []) or []:
            name = getattr(f, "name", None) or (f.get("name") if isinstance(f, dict) else None)
            if name and norm(name) == norm(display):
                return name
        return display

    def _dispatch(self, friend: str, msg: dict) -> None:
        self._note_dm_activity()
        loop = getattr(self.hub, "loop", None)
        payload = {"author": msg["author"] if is_group(friend) else "them", "name": msg["name"], "text": msg["text"],
                   "ts": msg["ts"], "id": msg["id"], "attachments": list(msg.get("attachments") or [])}
        for k in ("reply_to", "reply_to_name"):
            if k in msg:
                payload[k] = msg[k]
        for cb in list(self._callbacks):
            if loop is None:
                continue
            try:
                asyncio.run_coroutine_threadsafe(self._run_cb(cb, friend, payload), loop)
            except Exception:
                log.exception("incoming dispatch failed")

    async def _run_cb(self, cb: IncomingCb, friend: str, msg: dict) -> None:
        try:
            r = cb(friend, msg)
            if asyncio.iscoroutine(r):
                await r
        except Exception:
            log.exception("discord bridge on_incoming callback failed")

    # ================================================================ hub commands
    def _register_commands(self) -> None:
        hub = self.hub

        @hub.command("discord_bridge.status")
        def _status(data, client):
            return self.status

        @hub.command("discord_bridge.start")
        async def _start(data, client):
            return await self.start_bridge(takeover=bool((data or {}).get("takeover", True)))

        @hub.command("discord_bridge.stop")
        async def _stop(data, client):
            return await self.stop_bridge(close_client=bool((data or {}).get("close_client", True)))

        @hub.command("discord_bridge.show")
        async def _show(data, client):
            return await self.show()

        @hub.command("discord_bridge.hide")
        async def _hide(data, client):
            return await self.hide()

        @hub.command("discord_bridge.favorite_gifs")
        async def _favorite_gifs(data, client):
            return await self.favorite_gifs(refresh=bool((data or {}).get("refresh", False)))

        @hub.command("discord_bridge.groups")
        def _groups(data, client):
            return {"groups": self.known_groups()}

        @hub.command("discord_bridge.builds")
        async def _builds(data, client):
            return await asyncio.to_thread(self.builds)

        @hub.command("discord_bridge.read")
        async def _read(data, client):
            """Read-only (opens the DM, sends nothing): recent messages incl. resolved media."""
            d = data or {}
            friend = str(d.get("friend") or "").strip()
            if not friend:
                return {"error": "friend is required"}
            msgs = await self.read_messages(friend, int(d.get("limit") or 30), media=bool(d.get("media", True)),
                                            include_me=bool(d.get("include_me", False)))
            return {"messages": msgs, "error": self._last_error if not msgs else ""}

        @hub.command("discord_bridge.send")
        async def _send(data, client):
            d = data or {}
            friend, text = str(d.get("friend") or "").strip(), str(d.get("text") or "").strip()
            if not friend or not text:
                return {"ok": False, "error": "friend and text are required"}
            ok = await self.send(friend, text, reply_to=str(d.get("reply_to") or "") or None)
            return {"ok": ok, "status": self.last_send_status, "reply": self.last_reply,
                    "error": "" if self.last_send_status == "confirmed" else self._last_error}

        @hub.command("discord_bridge.send_image")
        async def _send_image(data, client):
            d = data or {}
            friend, path = str(d.get("friend") or "").strip(), str(d.get("path") or "").strip()
            if not friend or not path:
                return {"ok": False, "error": "friend and path are required"}
            ok = await self.send_image(friend, path, str(d.get("caption") or ""))
            return {"ok": ok, "status": self.last_send_status,
                    "error": "" if self.last_send_status == "confirmed" else self._last_error}

        @hub.command("discord_bridge.screenshot")
        async def _screenshot(data, client):
            p = await self.screenshot()
            if p is None:
                return {"error": f"no {self._label()} window to capture", "path": None, "url": None,
                        "title": self.last_shot_title}
            url = None
            try:
                url = self.core.file_url(p)
            except Exception:
                pass
            return {"path": str(p), "url": url, "title": self.last_shot_title}

        @hub.command("discord_bridge.send_favorite_gif")
        async def _send_favorite_gif(data, client):
            d = data or {}
            friend, slug = str(d.get("friend") or "").strip(), str(d.get("slug") or "").strip()
            if not friend or not slug:
                return {"ok": False, "error": "friend and slug are required"}
            ok = await self.send_favorite_gif(friend, slug)
            return {"ok": ok, "status": self.last_send_status,
                    "error": "" if self.last_send_status == "confirmed" else self._last_error}


def create(core) -> DiscordBridge:
    return DiscordBridge(core)
