"""Browser speech engine ("webspeech"): the Web Speech API of a hidden helper browser.

    MicCapture (Connor's selected mic) ──PCM──► WebSocket ──► page: MediaStreamTrackGenerator
        ──► SpeechRecognition.start(track) ──► browser vendor's cloud speech service
        ◄── {text, final, confidence, alternatives} ◄── WebSocket ◄── page

* The browser is Chrome for Testing from Connor\\tools\\chrome-for-testing\\<version>\\ (installed by
  connor.voice.webspeech_install). It runs headless (no window) with its own profile under
  data\\webspeech\\profile, inside a Windows job object that kills it with the core.
* The page never opens a microphone: Connor captures audio itself (so the selected input device,
  push-to-talk, local VAD gating and voice activation all work exactly like with Azure) and
  streams 16 kHz PCM to the page, which turns it into a MediaStreamTrack for the recognizer.
  No microphone permission is granted to the browser at all.
* Recognition itself happens on the browser vendor's servers: audio leaves the PC.

`WebSpeechSession` has the same surface as `AzureSTTSession` (push / start / finish / abort,
on_partial, error, seconds_pushed), so the voice service treats both engines the same way.
Sessions never log or emit transcripts: text only goes to the caller (the STT pipeline, which
post-corrects it, or the voice-activation gate).

Page protocol (one WebSocket, `/ws/<token>`; text frames are JSON, binary frames are audio):
    core → page  {"type":"start","id","gen","lang","interim":true,"max_alternatives":3,"phrases":[..]}
                 binary: uint32 LE session id + int16 LE mono PCM @ 16 kHz
                 {"type":"stop","id"}    finish: deliver the final result for audio so far, then end
                 {"type":"abort","id"}   drop the session without results
    page → core  {"type":"hello","ua","speech":bool,"track":bool,"phrases":bool}
                 {"type":"started","id","gen"}
                 {"type":"result","id","gen","final":bool,"text","confidence","alternatives":[{text,confidence}]}
                 {"type":"error","id","gen","error","message"}
                 {"type":"end","id","gen"}
`gen` counts restarts of one session: the recognizer ends by itself (silence, ~1 min limit,
network hiccup) and the core restarts it while the session is active (`RestartPolicy`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets as _secrets
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .. import paths

log = logging.getLogger(__name__)

ENGINE = "webspeech"
SR = 16000
BROWSER_DIR_NAME = "chrome-for-testing"
LAUNCH_TIMEOUT_S = 25.0          # browser start + page connect
STOP_TIMEOUT_S = 6.0             # finish(): wait this long for the final result
IDLE_SHUTDOWN_S = 15 * 60.0      # no session for this long -> the helper browser exits
MAX_ALTERNATIVES = 3
PRE_BUFFER_S = 30.0              # audio pushed before start() is kept up to this length
CLOUD_NOTE = ("Audio is sent to the browser vendor's cloud speech service (Google for Chrome) "
              "for recognition.")


class WebSpeechUnavailable(RuntimeError):
    """The engine can't run (browser missing, failed to start, page never connected)."""


# =========================================================================== browser discovery
def _version_key(name: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in name.split("."))
    except ValueError:
        return ()


def browsers_root() -> Path:
    return paths.TOOLS / BROWSER_DIR_NAME


def find_browser(root: Path | None = None) -> Path | None:
    """Newest complete Chrome for Testing install under tools\\chrome-for-testing (None = missing)."""
    root = root or browsers_root()
    try:
        dirs = [d for d in root.iterdir() if d.is_dir() and _version_key(d.name)]
    except OSError:
        return None
    for d in sorted(dirs, key=lambda d: _version_key(d.name), reverse=True):
        exe = d / "chrome-win64" / "chrome.exe"
        if exe.is_file() and (d / ".installed").exists():
            return exe
    return None


def browser_version(exe: Path | None) -> str:
    return exe.parent.parent.name if exe else ""


def language_for(stt: Any) -> str:
    """BCP-47 tag for recognition: the Azure language (the one locale both cloud engines use), else en-US."""
    return (getattr(stt, "azure_language", "") or "").strip() or "en-US"


def browser_args(exe: Path, url: str, profile: Path) -> list[str]:
    """Hidden, isolated, minimal helper browser. No microphone/camera access: audio comes from
    Connor over the page's WebSocket."""
    return [
        str(exe), "--headless", f"--user-data-dir={profile}",
        "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
        "--disable-background-networking", "--disable-component-update", "--disable-default-apps",
        "--disable-domain-reliability", "--disable-client-side-phishing-detection",
        "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication",
        "--deny-permission-prompts", "--mute-audio", "--metrics-recording-only", "--no-pings",
        "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows", "--log-level=3",
        url,
    ]


# =========================================================================== process cleanup
# Windows job object with KILL_ON_JOB_CLOSE (shared with the MCP stdio servers).
from ..winproc import Job as _Job  # noqa: E402


def kill_stale(profile: Path) -> int:
    """Kill helper browsers left over from an earlier core (matched by our profile dir)."""
    try:
        import psutil
    except Exception:
        return 0
    want = str(profile).lower()
    n = 0
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info["name"] or "").lower() != "chrome.exe":
                continue
            if any(want in (a or "").lower() for a in (p.info["cmdline"] or [])):
                p.kill()
                n += 1
        except Exception:
            continue
    return n


class BrowserProcess:
    """The real helper browser (tests use a fake with the same surface: pid / alive() / kill())."""

    def __init__(self, exe: Path, url: str, profile: Path):
        profile.mkdir(parents=True, exist_ok=True)
        self._job = _Job()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(browser_args(exe, url, profile), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=flags, close_fds=True)
        self.pid = self.proc.pid
        self._job.assign(self.proc)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        self._job.kill_all()
        if self.proc.poll() is None:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.pid)], capture_output=True,
                               timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:
                pass
            try:
                self.proc.kill()
                self.proc.wait(5)
            except Exception:
                pass
        self._job.close()


# =========================================================================== restart policy
ERROR_MESSAGES = {
    "network": "The browser could not reach its speech service (network error). Check the internet "
               "connection; the browser engine needs it.",
    "not-allowed": "The browser refused speech recognition (not allowed).",
    "service-not-allowed": "The browser's speech service is not available to this browser build.",
    "language-not-supported": "The browser's speech service does not support the language {lang!r}.",
    "audio-capture": "The browser could not read the audio stream.",
    "start-failed": "The browser could not start speech recognition: {message}",
    "bad-grammar": "The browser rejected the recognition settings.",
    "unsupported": "This browser has no usable speech recognition (Web Speech API).",
    "browser-exited": "The helper browser exited unexpectedly.",
    "restart-loop": "Speech recognition kept stopping right after it started.",
}
FATAL_ERRORS = {"not-allowed", "service-not-allowed", "language-not-supported", "audio-capture",
                "start-failed", "bad-grammar", "unsupported", "browser-exited"}


def error_message(code: str, lang: str = "", message: str = "") -> str:
    tpl = ERROR_MESSAGES.get(code) or f"Browser speech recognition error: {code}" + (f" ({message})" if message else "")
    try:
        return tpl.format(lang=lang, message=message or code)
    except Exception:
        return tpl


class RestartPolicy:
    """Decides what happens when the page reports `end` for a session that is still active.

    The recognizer ends by itself after silence ("no-speech"), after about a minute, or on a
    network hiccup - those restart (network with back-off, at most `max_network` in a row).
    Fatal errors (not allowed, unsupported language, ...) end the session with a message, and so
    does a restart loop (`max_quick` ends within `quick_window_s` without any result)."""

    def __init__(self, max_network: int = 3, max_quick: int = 8, quick_window_s: float = 20.0,
                 clock: Callable[[], float] = time.monotonic):
        self.max_network = max_network
        self.max_quick = max_quick
        self.quick_window_s = quick_window_s
        self.clock = clock
        self.last_error = ""
        self.network_in_row = 0
        self._ends: list[float] = []

    def on_error(self, code: str) -> None:
        self.last_error = code or ""

    def on_result(self) -> None:
        self.network_in_row = 0
        self._ends.clear()

    def on_end(self) -> tuple[str, float | str]:
        """-> ("restart", delay_s) | ("fail", error code)."""
        err, self.last_error = self.last_error, ""
        if err in FATAL_ERRORS:
            return "fail", err
        now = self.clock()
        self._ends = [t for t in self._ends if now - t < self.quick_window_s] + [now]
        if err == "network":
            self.network_in_row += 1
            if self.network_in_row > self.max_network:
                return "fail", "network"
            return "restart", min(4.0, 0.5 * 2 ** (self.network_in_row - 1))
        if len(self._ends) > self.max_quick:
            return "fail", "restart-loop"
        return "restart", 0.0


# =========================================================================== alternatives
def _canon_tokens(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def vocab_hits(text: str, words: list[str]) -> int:
    """How many dictionary entries appear (as whole words, spacing/case-insensitive) in text."""
    toks = _canon_tokens(text)
    joined = " " + " ".join(toks) + " "
    squashed = "".join(toks)
    hits = 0
    for w in words:
        wt = _canon_tokens(w)
        if not wt:
            continue
        if " " + " ".join(wt) + " " in joined:
            hits += 1
        elif len(wt) > 1 and len("".join(wt)) >= 6 and "".join(wt) in squashed:
            hits += 1                       # "quill feather" vs "quillfeather"
    return hits


def choose_alternative(alts: list[dict], words: list[str] | None, max_drop: float = 0.3) -> dict | None:
    """Pick the recognizer hypothesis to use: the top one, unless a lower-ranked alternative
    contains more of the user's dictionary words (names, custom words) and is not much less
    confident (confidence 0 = unknown, never penalised). alts: [{text, confidence}] best first."""
    alts = [a for a in (alts or []) if isinstance(a, dict) and (a.get("text") or "").strip()]
    if not alts:
        return None
    top = alts[0]
    if not words or len(alts) == 1:
        return top
    top_conf = float(top.get("confidence") or 0.0)
    best, best_hits = top, vocab_hits(top["text"], words)
    for a in alts[1:]:
        conf = float(a.get("confidence") or 0.0)
        if top_conf > 0 and conf > 0 and top_conf - conf > max_drop:
            continue
        h = vocab_hits(a["text"], words)
        if h > best_hits:
            best, best_hits = a, h
    return best


def join_segments(parts: list[str]) -> str:
    return re.sub(r"\s+", " ", " ".join(p.strip() for p in parts if p and p.strip())).strip()


# =========================================================================== page
PAGE_HTML = r"""<!doctype html><meta charset="utf-8"><title>Connor speech</title><body><script>
'use strict';
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
const token = location.pathname.split('/')[2];
const ws = new WebSocket('ws://' + location.host + '/ws/' + token);
ws.binaryType = 'arraybuffer';
const sessions = new Map();     // id -> {rec, gen, writer, ts, buf, stopping, last}
const MAX_BUF = 16000 * 30;
const send = (o) => { if (ws.readyState === 1) ws.send(JSON.stringify(o)); };
ws.onopen = () => send({type: 'hello', ua: navigator.userAgent, speech: !!SR,
  track: typeof MediaStreamTrackGenerator === 'function', phrases: typeof SpeechRecognitionPhrase === 'function'});
ws.onclose = () => { for (const s of sessions.values()) drop(s); sessions.clear(); };
ws.onmessage = (e) => {
  if (typeof e.data !== 'string') return audio(e.data);
  let m; try { m = JSON.parse(e.data); } catch { return; }
  if (m.type === 'start') start(m); else if (m.type === 'stop') stop(m); else if (m.type === 'abort') abort(m);
};
function drop(s) {
  const r = s.rec; s.rec = null;
  try { if (r) r.abort(); } catch {}
  try { if (s.track) s.track.stop(); } catch {}
  s.writer = null; s.track = null; s.open = false;
}
function write(s, f) {
  if (!s.writer) return;
  const ad = new AudioData({format: 'f32-planar', sampleRate: 16000, numberOfFrames: f.length,
                            numberOfChannels: 1, timestamp: s.ts, data: f});
  s.ts += Math.round(f.length * 1e6 / 16000);
  s.last = s.writer.write(ad).catch(() => {});
}
function audio(buf) {
  if (buf.byteLength < 6) return;
  const id = new DataView(buf).getUint32(0, true);
  const s = sessions.get(id); if (!s) return;
  const pcm = new Int16Array(buf, 4, (buf.byteLength - 4) >> 1);
  const f = new Float32Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) f[i] = pcm[i] / 32768;
  if (s.rec && s.writer && s.open) { write(s, f); return; }
  s.buf.push(f); s.bufN = (s.bufN || 0) + f.length;
  while (s.bufN > MAX_BUF && s.buf.length) s.bufN -= s.buf.shift().length;
}
function start(m) {
  let s = sessions.get(m.id);
  if (!s) { s = {id: m.id, buf: [], bufN: 0, ts: 0}; sessions.set(m.id, s); }
  drop(s);
  s.gen = m.gen; s.stopping = false;
  const gen = m.gen, id = m.id;
  if (!SR || typeof MediaStreamTrackGenerator !== 'function') {
    send({type: 'error', id, gen, error: 'unsupported', message: ''}); send({type: 'end', id, gen}); return;
  }
  const track = new MediaStreamTrackGenerator({kind: 'audio'});
  const r = new SR();
  r.lang = m.lang || 'en-US'; r.continuous = true; r.interimResults = m.interim !== false;
  r.maxAlternatives = m.max_alternatives || 3;
  if (m.phrases && m.phrases.length && typeof SpeechRecognitionPhrase === 'function') {
    try { r.phrases = m.phrases.map(p => new SpeechRecognitionPhrase(String(p), m.boost || 5.0)); } catch {}
  }
  const mine = () => s.rec === r;
  let shown = '';
  // audio written before the recognizer listens is lost: hold it until it has started
  const open = () => {
    if (!mine() || s.open) return;
    s.open = true;
    const pending = s.buf; s.buf = []; s.bufN = 0;
    for (const f of pending) write(s, f);
  };
  r.onstart = () => { if (!mine()) return; open(); send({type: 'started', id, gen}); };
  r.onaudiostart = open;
  r.onresult = (e) => {
    if (!mine()) return;
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const res = e.results[i];
      if (!res.isFinal) continue;
      const alts = Array.from(res).map(a => ({text: a.transcript, confidence: a.confidence}));
      send({type: 'result', id, gen, final: true, text: alts[0] ? alts[0].text : '',
            confidence: alts[0] ? alts[0].confidence : 0, alternatives: alts});
    }
    let interim = '';
    for (let i = 0; i < e.results.length; i++) if (!e.results[i].isFinal) interim += e.results[i][0].transcript;
    if (interim !== shown) {
      shown = interim;
      send({type: 'result', id, gen, final: false, text: interim, confidence: 0, alternatives: []});
    }
  };
  r.onerror = (e) => { if (mine()) send({type: 'error', id, gen, error: e.error || 'unknown', message: e.message || ''}); };
  r.onend = () => {
    if (!mine()) return;
    send({type: 'end', id, gen});
    drop(s);
    if (s.stopping) sessions.delete(id);
  };
  s.rec = r; s.track = track; s.writer = track.writable.getWriter(); s.ts = 0; s.open = false;
  try { r.start(track); }
  catch (err) {
    s.rec = null;
    send({type: 'error', id, gen, error: 'start-failed', message: String(err)}); send({type: 'end', id, gen});
    return;
  }
  // the recognizer only starts listening once frames flow: prime it with a little silence
  // (the held audio follows on audiostart; a timer covers a missing event)
  for (let i = 0; i < 10; i++) write(s, new Float32Array(320));
  setTimeout(open, 1500);
}
async function stop(m) {
  const s = sessions.get(m.id);
  if (!s || !s.rec) { sessions.delete(m.id); send({type: 'end', id: m.id, gen: s ? s.gen : m.gen}); return; }
  s.stopping = true;
  const r = s.rec;
  try { await s.last; } catch {}
  await new Promise(res => setTimeout(res, 60));
  try { r.stop(); } catch { send({type: 'end', id: m.id, gen: s.gen}); drop(s); sessions.delete(m.id); }
}
function abort(m) {
  const s = sessions.get(m.id); if (!s) return;
  sessions.delete(m.id); drop(s);
}
</script>"""


# =========================================================================== host
class WebSpeechHost:
    """One hidden helper browser + page, shared by all sessions.

    Runs its own asyncio loop on a daemon thread (sessions are driven from audio threads and
    executors, like the Azure SDK). The browser is launched on first use and exits after
    IDLE_SHUTDOWN_S without sessions, on shutdown(), or with the core (job object).
    launcher(url) -> process-like (pid, alive(), kill()); tests pass a fake browser."""

    def __init__(self, find: Callable[[], Path | None] = find_browser,
                 launcher: Callable[[str], Any] | None = None, profile: Path | None = None,
                 idle_shutdown_s: float = IDLE_SHUTDOWN_S, on_status: Callable[[dict], None] | None = None):
        self._find = find
        self._launcher = launcher
        self.profile = profile or (paths.DATA / "webspeech" / "profile")
        self.idle_shutdown_s = idle_shutdown_s
        self.on_status = on_status
        self.token = _secrets.token_urlsafe(18)
        self.loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_ready = threading.Event()
        self._start_lock = threading.Lock()
        self._runner = None
        self.port = 0
        self.proc = None
        self._ws = None
        self._hello = threading.Event()
        self.page_info: dict = {}
        self._out: asyncio.Queue | None = None
        self._sessions: dict[int, "WebSpeechSession"] = {}
        self._next_id = 1
        self._lock = threading.Lock()
        self._last_used = time.monotonic()
        self.last_error = ""
        self.closed = False
        self.launches = 0

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        exe = self._find()
        return {"engine": ENGINE, "installed": exe is not None, "browser": str(exe) if exe else "",
                "version": browser_version(exe), "running": self.running, "last_error": self.last_error,
                "sessions": len(self._sessions), "note": CLOUD_NOTE}

    @property
    def running(self) -> bool:
        return bool(self.proc is not None and self._ws is not None and not self._ws.closed and self._hello.is_set())

    def _status_changed(self) -> None:
        if self.on_status:
            try:
                self.on_status(self.status())
            except Exception:
                log.debug("webspeech status callback failed", exc_info=True)

    # ------------------------------------------------------------------ loop thread
    def _ensure_loop(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._loop_ready.clear()
        self._thread = threading.Thread(target=self._thread_main, name="connor-webspeech", daemon=True)
        self._thread.start()
        if not self._loop_ready.wait(10):
            raise WebSpeechUnavailable("browser speech engine: helper thread did not start")

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self.loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
            self._loop_ready.set()
            loop.create_task(self._writer())
            loop.create_task(self._watchdog())
            loop.run_forever()
        except Exception as e:
            self.last_error = f"browser speech engine: {type(e).__name__}: {e}"
            log.exception("webspeech host loop failed")
        finally:
            self._loop_ready.set()
            try:
                tasks = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in tasks:
                    t.cancel()
                if tasks:
                    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                if self._runner is not None:
                    loop.run_until_complete(self._runner.cleanup())
            except Exception:
                log.debug("webspeech loop cleanup", exc_info=True)
            loop.close()

    async def _serve(self) -> None:
        from aiohttp import web
        app = web.Application()
        app.router.add_get("/p/{token}/", self._page)
        app.router.add_get("/ws/{token}", self._ws_handler)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self._out = asyncio.Queue()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/p/{self.token}/"

    async def _page(self, request):
        from aiohttp import web
        if request.match_info["token"] != self.token:
            raise web.HTTPNotFound()
        return web.Response(text=PAGE_HTML, content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def _ws_handler(self, request):
        from aiohttp import WSMsgType, web
        origin = request.headers.get("Origin", "")
        if request.match_info["token"] != self.token or origin != f"http://127.0.0.1:{self.port}":
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
        await ws.prepare(request)
        old, self._ws = self._ws, ws
        if old is not None and not old.closed:
            await old.close()
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        self._on_page(json.loads(msg.data))
                    except Exception:
                        log.exception("webspeech: bad page message")
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            if self._ws is ws:
                self._ws = None
                self._hello.clear()
                self._fail_all("browser-exited")
                self._status_changed()
        return ws

    async def _writer(self) -> None:
        assert self._out is not None
        while True:
            item = await self._out.get()
            ws = self._ws
            if ws is None or ws.closed:
                continue
            try:
                if isinstance(item, (bytes, bytearray)):
                    await ws.send_bytes(bytes(item))
                else:
                    await ws.send_str(json.dumps(item))
            except Exception:
                log.debug("webspeech: send failed", exc_info=True)

    async def _watchdog(self) -> None:
        while not self.closed:
            await asyncio.sleep(1.0)
            p = self.proc
            if p is None:
                continue
            if not p.alive():
                log.warning("webspeech: helper browser exited (pid %s)", getattr(p, "pid", "?"))
                self.proc = None
                self._hello.clear()
                self.last_error = error_message("browser-exited")
                self._fail_all("browser-exited")
                self._status_changed()
            elif not self._sessions and time.monotonic() - self._last_used > self.idle_shutdown_s:
                log.info("webspeech: helper browser idle - closing it")
                self._kill_browser()
                self._status_changed()

    # ------------------------------------------------------------------ browser lifecycle
    def ensure_started(self, timeout: float = LAUNCH_TIMEOUT_S) -> None:
        """Blocking: launch the helper browser (if needed) and wait until the page is connected."""
        if self.closed:
            raise WebSpeechUnavailable("browser speech engine was shut down")
        self._last_used = time.monotonic()
        if self.running and self.proc is not None and self.proc.alive():
            return
        with self._start_lock:
            if self.running and self.proc is not None and self.proc.alive():
                return
            self._ensure_loop()
            if self.proc is not None:
                self._kill_browser()
            exe = self._find() if self._launcher is None else None
            if self._launcher is None and exe is None:
                self.last_error = ("The browser speech engine is not installed. Install it in Settings > "
                                   "Voice (Chrome for Testing, about 200 MB download).")
                raise WebSpeechUnavailable(self.last_error)
            self._hello.clear()
            try:
                if self._launcher is not None:
                    self.proc = self._launcher(self.url)
                else:
                    kill_stale(self.profile)
                    self.proc = BrowserProcess(exe, self.url, self.profile)
                self.launches += 1
            except Exception as e:
                self.last_error = f"The helper browser failed to start: {type(e).__name__}: {e}"
                raise WebSpeechUnavailable(self.last_error) from e
            log.info("webspeech: helper browser started (pid %s, %s)", getattr(self.proc, "pid", "?"),
                     browser_version(exe) if exe else "custom launcher")
            if not self._hello.wait(timeout):
                self._kill_browser()
                self.last_error = f"The helper browser did not load its speech page within {timeout:.0f}s."
                raise WebSpeechUnavailable(self.last_error)
            info = self.page_info
            if not info.get("speech") or not info.get("track"):
                self._kill_browser()
                self.last_error = error_message("unsupported")
                raise WebSpeechUnavailable(self.last_error)
            self.last_error = ""
        self._status_changed()

    def _kill_browser(self) -> None:
        p, self.proc = self.proc, None
        self._hello.clear()
        ws = self._ws
        if ws is not None and self.loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(ws.close(), self.loop)
            except Exception:
                pass
        if p is not None:
            try:
                p.kill()
            except Exception:
                log.debug("webspeech: kill failed", exc_info=True)

    def shutdown(self) -> None:
        """Stop every session, kill the browser, stop the loop. Safe to call twice."""
        self.closed = True
        self._fail_all("aborted", quiet=True)
        self._kill_browser()
        loop = self.loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=5)

    def reopen(self) -> None:
        """Allow use again after shutdown() (engine switched back)."""
        self.closed = False

    # ------------------------------------------------------------------ sessions
    def _register(self, sess: "WebSpeechSession") -> int:
        with self._lock:
            sid = self._next_id
            self._next_id += 1
            self._sessions[sid] = sess
        self._last_used = time.monotonic()
        return sid

    def _unregister(self, sid: int) -> None:
        with self._lock:
            self._sessions.pop(sid, None)
        self._last_used = time.monotonic()

    def send(self, item: dict | bytes) -> None:
        loop, q = self.loop, self._out
        if loop is None or q is None:
            return
        try:
            loop.call_soon_threadsafe(q.put_nowait, item)
        except RuntimeError:
            pass

    def send_audio(self, sid: int, pcm16: bytes) -> None:
        self.send(struct.pack("<I", sid) + pcm16)

    def call_later(self, delay: float, fn: Callable[[], None]) -> None:
        loop = self.loop
        if loop is None:
            return
        loop.call_soon_threadsafe(lambda: loop.call_later(max(0.0, delay), fn))

    def _on_page(self, m: dict) -> None:
        t = m.get("type")
        if t == "hello":
            self.page_info = m
            self._hello.set()
            return
        with self._lock:
            sess = self._sessions.get(int(m.get("id") or 0))
        if sess is not None:
            sess._on_page(m)

    def _fail_all(self, code: str, quiet: bool = False) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            s._fail(code, quiet=quiet)


_host: WebSpeechHost | None = None
_host_lock = threading.Lock()


def get_host(**kw) -> WebSpeechHost:
    """The process-wide helper (created on first use)."""
    global _host
    with _host_lock:
        if _host is None or _host.closed:
            _host = WebSpeechHost(**kw)
        return _host


def shutdown_host() -> None:
    global _host
    with _host_lock:
        h, _host = _host, None
    if h is not None:
        h.shutdown()


# =========================================================================== session
def float_to_pcm16(x: np.ndarray) -> bytes:
    return (np.clip(np.asarray(x, np.float32), -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class WebSpeechSession:
    """One recognition (a push-to-talk hold, a continuous-mode utterance, a voice-activation
    segment). Same surface as AzureSTTSession: push() audio from any thread, start() (blocking:
    may launch the browser), finish() -> final text, abort().

    on_partial(text) gets the running transcript (finals so far + current interim), from the
    host thread. Finals pick the hypothesis that best matches `phrases` (the user's dictionary)
    among the recognizer's alternatives; the text is otherwise raw - the caller post-corrects."""

    seconds_pushed = 0.0        # nothing is billed to Connor's Azure account (usage accounting)

    def __init__(self, language: str, on_partial: Callable[[str], None] | None = None,
                 phrases: list[str] | None = None, profanity: str = "masked",
                 host: WebSpeechHost | None = None, bias_phrases: bool = False,
                 policy: RestartPolicy | None = None):
        self.language = language or "en-US"
        self.on_partial = on_partial
        self.phrases = list(phrases or [])
        self.bias_phrases = bias_phrases       # send phrases to the recognizer (on-device only)
        self.host = host or get_host()
        self.policy = policy or RestartPolicy()
        self.segments: list[str] = []
        self.interim = ""
        self.error: str | None = None
        self.error_kind = ""
        self.restarts = 0
        self._id = 0
        self._gen = 0
        self._pre: list[bytes] = []
        self._pre_n = 0
        self._samples = 0
        self._lock = threading.Lock()
        self._started = False
        self._stopping = False
        self._closed = False
        self._done = threading.Event()

    @property
    def audio_seconds(self) -> float:
        return self._samples / SR

    # ------------------------------------------------------------------ API
    def prepare(self) -> None:
        """Nothing to build ahead (the browser is shared); launching it is start()'s job."""

    def start(self) -> None:
        """Blocking: makes sure the helper browser runs, then starts recognition and sends the
        audio pushed so far. Raises WebSpeechUnavailable."""
        try:
            self.host.ensure_started()
        except WebSpeechUnavailable as e:
            self.error, self.error_kind = str(e), "unavailable"
            self._done.set()
            raise
        with self._lock:
            if self._closed:
                return
            self._id = self.host._register(self)
            self._send_start()
            for b in self._pre:
                self.host.send_audio(self._id, b)
            self._pre.clear()
            self._pre_n = 0
            self._started = True

    def _send_start(self) -> None:
        msg = {"type": "start", "id": self._id, "gen": self._gen, "lang": self.language,
               "interim": True, "max_alternatives": MAX_ALTERNATIVES}
        if self.bias_phrases and self.phrases:
            msg["phrases"] = self.phrases[:200]
        self.host.send(msg)

    def push(self, audio16k: np.ndarray) -> None:
        b = float_to_pcm16(audio16k)
        if not b:
            return
        with self._lock:
            if self._closed or self._stopping:
                return
            self._samples += len(b) // 2
            if not self._started:
                self._pre.append(b)
                self._pre_n += len(b) // 2
                while self._pre_n > PRE_BUFFER_S * SR and len(self._pre) > 1:
                    self._pre_n -= len(self._pre.pop(0)) // 2
                return
            sid = self._id
        self.host.send_audio(sid, b)

    def finish(self, timeout: float = STOP_TIMEOUT_S) -> str:
        """Stop sending audio, wait for the final result of what was said, return the text."""
        with self._lock:
            self._stopping = True
            started, sid = self._started, self._id
        if started and not self._done.is_set():
            self.host.send({"type": "stop", "id": sid})
            self._done.wait(timeout)
        self._close()
        with self._lock:
            parts = list(self.segments)
            if self.interim.strip():
                parts.append(self.interim)     # never finalised before the stop: keep the words
        return join_segments(parts)

    def abort(self) -> None:
        with self._lock:
            if self._closed:
                return
            started, sid = self._started, self._id
        if started:
            self.host.send({"type": "abort", "id": sid})
        self._close()

    def _close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._pre.clear()
            sid = self._id
        self._done.set()
        if sid:
            self.host._unregister(sid)

    # ------------------------------------------------------------------ page events (host thread)
    def _partial(self) -> None:
        cb = self.on_partial
        if cb is None:
            return
        with self._lock:
            text = join_segments(self.segments + [self.interim])
        if text:
            try:
                cb(text)
            except Exception:
                log.debug("webspeech partial callback failed", exc_info=True)

    def _on_page(self, m: dict) -> None:
        if int(m.get("gen", -1)) != self._gen or self._closed:
            return
        t = m.get("type")
        if t == "result":
            if m.get("final"):
                alt = choose_alternative(m.get("alternatives") or [{"text": m.get("text") or "",
                                                                     "confidence": m.get("confidence") or 0}],
                                         self.phrases)
                with self._lock:
                    if alt is not None:
                        self.segments.append(alt["text"].strip())
                    self.interim = ""
                self.policy.on_result()
            else:
                with self._lock:
                    self.interim = (m.get("text") or "").strip()
            self._partial()
        elif t == "error":
            code = str(m.get("error") or "unknown")
            if code == "phrases-not-supported":
                self.bias_phrases = False          # cloud recognition: no contextual biasing
                return
            if code in ("no-speech", "aborted"):
                self.policy.on_error(code)
                return
            self.policy.on_error(code)
            if code not in ("network",):
                self.error_kind = code
                self.error = error_message(code, self.language, str(m.get("message") or ""))
        elif t == "end":
            self._on_end()

    def _on_end(self) -> None:
        with self._lock:
            stopping, closed = self._stopping, self._closed
            if self.interim and stopping:
                # the recognizer ended without finalising the last words
                self.segments.append(self.interim)
                self.interim = ""
        if stopping or closed:
            self._done.set()
            return
        action, arg = self.policy.on_end()
        if action == "fail":
            self._fail(str(arg))
            return
        # still active: carry on with a fresh recognizer (audio in between is buffered by the page)
        with self._lock:
            if self.interim:
                self.segments.append(self.interim)
                self.interim = ""
            self._gen += 1
            self.restarts += 1
        self.error, self.error_kind = None, ""
        if arg:
            self.host.call_later(float(arg), self._restart_now)
        else:
            self._restart_now()

    def _restart_now(self) -> None:
        with self._lock:
            if self._closed or self._stopping:
                return
        self._send_start()

    def _fail(self, code: str, quiet: bool = False) -> None:
        if not quiet:
            self.error_kind = code
            self.error = error_message(code, self.language)
        with self._lock:
            self._stopping = True
        self._done.set()


# =========================================================================== voice activation stream
class WebSpeechStream:
    """Always-on recognition for voice activation (wake mode) with the browser engine.

    Connor's mic + local VAD (ContinuousListener, never one-shot): every speech segment opens a
    browser session, so only speech is sent to the cloud. Results go to `deliver(text, final)`
    (VoiceService.ingest_transcript -> the wake gate); nothing is logged or emitted here.
    Segments that start while Connor is speaking report no partials (they might be Connor's
    own voice) and are dropped at the end if they echo what Connor said.
    Same surface as ContinuousListener for the wake-mode code: start(open_mic) / stop() / hearing."""

    def __init__(self, stt_settings: Any, new_session: Callable[[Callable[[str], None] | None], Any],
                 deliver: Callable[[str, bool], None], mic_factory, tts_speaking=lambda: False,
                 output_level=lambda lb: 0.0, is_echo: Callable[[str], bool] = lambda t: False,
                 vad_factory=None, run: Callable[[Callable[[], None]], None] | None = None):
        from .continuous import ContinuousListener, ListenerCallbacks
        self.new_session = new_session
        self.deliver = deliver
        self.is_echo = is_echo
        self._run = run or (lambda fn: threading.Thread(target=fn, name="webspeech-seg", daemon=True).start())
        self._cur = None
        self._lock = threading.Lock()
        cbs = ListenerCallbacks(on_segment_start=self._seg_start, on_segment_audio=self._seg_audio,
                                on_utterance=self._utterance, on_discard=self._discard)
        kw = {"vad_factory": vad_factory} if vad_factory is not None else {}
        self.listener = ContinuousListener(stt_settings, cbs, tts_speaking=tts_speaking,
                                           output_level=output_level, mic_factory=mic_factory,
                                           one_shot=False, idle_off_s=0.0, **kw)
        self.listener.barge_enabled = bool(getattr(stt_settings, "barge_in", True))

    @property
    def hearing(self) -> bool:
        return self.listener.hearing

    @property
    def mic(self):
        return self.listener.mic

    def start(self, open_mic: bool = True) -> None:
        self.listener.start(open_mic=open_mic)

    def feed(self, chunk: np.ndarray) -> None:
        self.listener.feed(chunk)

    def drain(self, timeout: float = 5.0) -> None:
        self.listener.drain(timeout)

    def stop(self) -> None:
        self.listener.stop()
        with self._lock:
            cur, self._cur = self._cur, None
        if cur is not None:
            cur.abort()

    # ------------------------------------------------------------------ listener callbacks (VAD thread)
    def _seg_start(self, preroll: np.ndarray, overlapped: bool) -> None:
        partial = None if overlapped else (lambda t: self.deliver(t, False))
        sess = self.new_session(partial)
        sess.push(preroll)
        with self._lock:
            old, self._cur = self._cur, sess
        if old is not None:
            old.abort()

        def go():
            try:
                sess.start()
            except Exception as e:
                log.warning("webspeech: voice activation segment failed to start: %s", e)
        self._run(go)

    def _seg_audio(self, w: np.ndarray) -> None:
        cur = self._cur
        if cur is not None:
            cur.push(w)

    def _utterance(self, info) -> None:
        with self._lock:
            sess, self._cur = self._cur, None
        if sess is None:
            return
        check = bool(getattr(info, "check_echo", False))

        def go():
            try:
                text = sess.finish()
            except Exception:
                log.debug("webspeech: finishing a segment failed", exc_info=True)
                return
            if not text or (check and self.is_echo(text)):
                return
            self.deliver(text, True)
        self._run(go)

    def _discard(self, reason: str) -> None:
        with self._lock:
            sess, self._cur = self._cur, None
        if sess is not None:
            sess.abort()
