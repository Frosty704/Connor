"""Browser speech engine (stt_webspeech.py) with a FAKE browser: no real browser is launched.

The fake connects to the host's page WebSocket exactly like the page does and answers the
page protocol (hello / started / result / error / end), so the real host, WebSocket transport,
session state machine, restart policy and service wiring are exercised."""
import asyncio
import json
import struct
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import stt_webspeech as ws

SR = 16000


# ======================================================================== fake browser
class FakeBrowser:
    """Process-like (pid / alive() / kill()) fake for WebSpeechHost(launcher=...)."""

    made: list = []

    def __init__(self, url: str, hello: dict | None = None, on_stop=None):
        self.url, self.pid, self._alive = url, 40000 + len(FakeBrowser.made), True
        self.msgs: list[dict] = []
        self.audio: dict[int, int] = {}            # session id -> samples received
        self.audio_first: dict[int, int] = {}      # session id -> first sample value seen
        self.hello = hello or {"type": "hello", "ua": "fake", "speech": True, "track": True, "phrases": True}
        self.on_stop = on_stop                     # fn(browser, msg) -> None (default: just "end")
        self.killed = False
        self.loop = asyncio.new_event_loop()
        self._ws = None
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        FakeBrowser.made.append(self)

    # -- process surface
    def alive(self) -> bool:
        return self._alive

    def kill(self) -> None:
        self.killed = True
        self.crash()

    def crash(self) -> None:
        self._alive = False
        w = self._ws
        if w is not None and not w.closed and self.thread.is_alive():
            async def close():
                await w.close()
            try:
                asyncio.run_coroutine_threadsafe(close(), self.loop)
            except RuntimeError:
                pass

    # -- page side
    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    async def _main(self) -> None:
        import aiohttp
        base = self.url.split("/p/")[0]
        token = self.url.rstrip("/").split("/")[-1]
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(base.replace("http", "ws") + f"/ws/{token}", origin=base) as w:
                self._ws = w
                await w.send_str(json.dumps(self.hello))
                self._ready.set()
                async for msg in w:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        sid = struct.unpack("<I", msg.data[:4])[0]
                        pcm = np.frombuffer(msg.data[4:], "<i2")
                        self.audio_first.setdefault(sid, int(pcm[0]) if len(pcm) else 0)
                        self.audio[sid] = self.audio.get(sid, 0) + len(pcm)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        m = json.loads(msg.data)
                        self.msgs.append(m)
                        if m["type"] == "start":
                            await w.send_str(json.dumps({"type": "started", "id": m["id"], "gen": m["gen"]}))
                        elif m["type"] == "stop":
                            if self.on_stop:
                                self.on_stop(self, m)
                            self.send({"type": "end", "id": m["id"], "gen": self.gen_of(m["id"])})
                    else:
                        break
        self._alive = False

    def send(self, obj: dict) -> None:
        w = self._ws
        if w is not None and not w.closed:
            fut = asyncio.run_coroutine_threadsafe(w.send_str(json.dumps(obj)), self.loop)
            if threading.current_thread() is not self.thread:
                fut.result(5)

    def gen_of(self, sid: int) -> int:
        starts = [m for m in self.msgs if m["type"] == "start" and m["id"] == sid]
        return starts[-1]["gen"] if starts else 0

    def starts(self, sid: int | None = None) -> list[dict]:
        return [m for m in self.msgs if m["type"] == "start" and (sid is None or m["id"] == sid)]

    def final(self, sid: int, alts: list[tuple[str, float]], gen: int | None = None) -> None:
        a = [{"text": t, "confidence": c} for t, c in alts]
        self.send({"type": "result", "id": sid, "gen": self.gen_of(sid) if gen is None else gen, "final": True,
                   "text": a[0]["text"], "confidence": a[0]["confidence"], "alternatives": a})

    def interim(self, sid: int, text: str) -> None:
        self.send({"type": "result", "id": sid, "gen": self.gen_of(sid), "final": False, "text": text,
                   "confidence": 0, "alternatives": []})

    def error(self, sid: int, code: str) -> None:
        self.send({"type": "error", "id": sid, "gen": self.gen_of(sid), "error": code, "message": ""})

    def end(self, sid: int) -> None:
        self.send({"type": "end", "id": sid, "gen": self.gen_of(sid)})


def wait_for(pred, timeout=5.0):
    t = time.monotonic() + timeout
    while time.monotonic() < t:
        if pred():
            return True
        time.sleep(0.01)
    return False


def first_sid(b: "FakeBrowser") -> int:
    assert wait_for(lambda: b.starts())
    return b.starts()[0]["id"]


@pytest.fixture
def host(tmp_path):
    FakeBrowser.made = []
    opts: dict = {}
    h = ws.WebSpeechHost(launcher=lambda url: FakeBrowser(url, **opts), find=lambda: None,
                         profile=tmp_path / "profile")
    h.fake_opts = opts
    yield h
    h.shutdown()


def tone(n: int, value: int = 1000) -> np.ndarray:
    return np.full(n, value / 32767.0, np.float32)


# ======================================================================== page protocol
def test_page_protocol_roundtrip(host):
    partials = []
    s = ws.WebSpeechSession("de-DE", on_partial=partials.append, phrases=["Zebadee"], host=host)
    s.push(tone(1600, 1234))                 # before start(): buffered, sent right after the start message
    s.start()
    b = FakeBrowser.made[0]
    assert wait_for(lambda: b.starts())
    st = b.starts()[0]
    assert st["lang"] == "de-DE" and st["max_alternatives"] == 3 and st["interim"] is True and st["gen"] == 0
    assert "phrases" not in st               # cloud recognition: no contextual biasing sent by default
    s.push(tone(3200))
    assert wait_for(lambda: b.audio.get(st["id"]) == 4800)
    assert b.audio_first[st["id"]] == 1234   # the pre-start audio came first, PCM16 with the id prefix
    b.interim(st["id"], "hello")
    assert wait_for(lambda: partials and partials[-1] == "hello")
    b.final(st["id"], [("hello there", 0.9)])
    b.interim(st["id"], "general")
    assert wait_for(lambda: partials[-1] == "hello there general")
    b.on_stop = lambda br, m: br.final(m["id"], [("general Kenobi", 0.8)])
    assert s.finish() == "hello there general Kenobi"
    assert any(m["type"] == "stop" for m in b.msgs)
    assert host._sessions == {}               # unregistered
    s.push(tone(10))                          # after finish: ignored, no error
    assert s.error is None


def test_page_html_is_self_contained():
    html = ws.PAGE_HTML
    for needle in ("MediaStreamTrackGenerator", "r.start(track)", "maxAlternatives", "'hello'", "'end'"):
        assert needle in html
    assert "getUserMedia" not in html        # the page never opens a microphone


def test_websocket_rejects_wrong_token_and_origin(host):
    import aiohttp
    host._ensure_loop()

    async def go():
        async with aiohttp.ClientSession() as s:
            base = f"http://127.0.0.1:{host.port}"
            r1 = await s.get(f"{base}/p/wrong/")
            ok = await s.get(f"{base}/p/{host.token}/")
            body = await ok.text()
            with pytest.raises(aiohttp.WSServerHandshakeError):
                await s.ws_connect(f"ws://127.0.0.1:{host.port}/ws/{host.token}", origin="http://evil.example")
            with pytest.raises(aiohttp.WSServerHandshakeError):
                await s.ws_connect(f"ws://127.0.0.1:{host.port}/ws/nope", origin=base)
            return r1.status, ok.status, body
    s1, s2, body = asyncio.run(go())
    assert s1 == 404 and s2 == 200 and "SpeechRecognition" in body


def test_unsupported_browser_is_reported(host):
    host.fake_opts["hello"] = {"type": "hello", "speech": False, "track": False}
    s = ws.WebSpeechSession("en-US", host=host)
    with pytest.raises(ws.WebSpeechUnavailable):
        s.start()
    assert "Web Speech" in s.error
    assert FakeBrowser.made[0].killed


def test_missing_browser_message(tmp_path):
    h = ws.WebSpeechHost(find=lambda: None, profile=tmp_path / "p")
    try:
        s = ws.WebSpeechSession("en-US", host=h)
        with pytest.raises(ws.WebSpeechUnavailable, match="not installed"):
            s.start()
        assert h.status()["installed"] is False
    finally:
        h.shutdown()


def test_find_browser_needs_complete_install(tmp_path):
    root = tmp_path / "chrome-for-testing"
    for v, marker in (("150.0.1.2", True), ("156.0.8078.80", True), ("160.0.0.1", False), ("junk", True)):
        exe = root / v / "chrome-win64" / "chrome.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        if marker:
            (root / v / ".installed").write_text("{}")
    found = ws.find_browser(root)
    assert found is not None and ws.browser_version(found) == "156.0.8078.80"   # 160 is incomplete
    assert ws.find_browser(tmp_path / "nothing") is None


def test_language_resolution():
    ns = types.SimpleNamespace
    assert ws.language_for(ns(azure_language="fr-FR")) == "fr-FR"          # one locale for both cloud engines
    assert ws.language_for(ns(azure_language=" ")) == "en-US"
    assert ws.language_for(ns()) == "en-US"


def test_browser_args_hidden_isolated_no_mic(tmp_path):
    a = ws.browser_args(Path("C:/x/chrome.exe"), "http://127.0.0.1:1/p/t/", tmp_path / "prof")
    assert "--headless" in a and f"--user-data-dir={tmp_path / 'prof'}" in a
    assert "--deny-permission-prompts" in a and "--mute-audio" in a
    assert not any("fake-ui-for-media" in x or "fake-device" in x or "remote-debugging" in x for x in a)
    assert a[-1] == "http://127.0.0.1:1/p/t/"


# ======================================================================== restart on end
def test_restart_on_end_while_active(host):
    s = ws.WebSpeechSession("en-US", host=host)
    s.start()
    b = FakeBrowser.made[0]
    sid = first_sid(b)
    b.final(sid, [("first part", 0.9)])
    b.error(sid, "no-speech")
    b.end(sid)                                         # the recognizer stopped by itself
    assert wait_for(lambda: len(b.starts(sid)) == 2)
    assert b.starts(sid)[1]["gen"] == 1 and s.restarts == 1
    b.final(sid, [("stale", 0.9)], gen=0)              # results of the old recognizer are ignored
    b.final(sid, [("second part", 0.9)])
    assert wait_for(lambda: len(s.segments) == 2)
    assert s.finish() == "first part second part"
    assert s.error is None


def test_interim_kept_when_recognizer_ends(host):
    s = ws.WebSpeechSession("en-US", host=host)
    s.start()
    b = FakeBrowser.made[0]
    sid = first_sid(b)
    b.interim(sid, "never finalised")
    b.end(sid)
    assert wait_for(lambda: len(b.starts(sid)) == 2)
    assert s.finish() == "never finalised"


def test_network_errors_back_off_then_fail(host):
    s = ws.WebSpeechSession("en-US", host=host, policy=ws.RestartPolicy(max_network=2))
    s.start()
    b = FakeBrowser.made[0]
    sid = first_sid(b)
    for n in range(2):
        b.error(sid, "network")
        b.end(sid)
        assert wait_for(lambda: len(b.starts(sid)) == n + 2, timeout=4), n     # 0.5 s, then 1 s back-off
    b.error(sid, "network")
    b.end(sid)
    assert wait_for(lambda: s.error is not None)
    assert s.error_kind == "network" and "network" in s.error
    assert s.finish(timeout=0.5) == ""
    assert len(b.starts(sid)) == 3


def test_fatal_error_ends_session(host):
    s = ws.WebSpeechSession("xx-YY", host=host)
    s.start()
    b = FakeBrowser.made[0]
    sid = first_sid(b)
    b.error(sid, "language-not-supported")
    b.end(sid)
    assert wait_for(lambda: s._done.is_set())
    assert "xx-YY" in s.error and s.error_kind == "language-not-supported"
    assert len(b.starts(sid)) == 1


def test_phrases_not_supported_disables_biasing(host):
    s = ws.WebSpeechSession("en-US", host=host, phrases=["Zebadee"], bias_phrases=True)
    s.start()
    b = FakeBrowser.made[0]
    sid = first_sid(b)
    assert b.starts()[0]["phrases"] == ["Zebadee"]
    b.error(sid, "phrases-not-supported")
    b.end(sid)
    assert wait_for(lambda: len(b.starts(sid)) == 2)
    assert "phrases" not in b.starts(sid)[1] and s.error is None
    s.abort()


def test_restart_policy_rules():
    now = [0.0]
    p = ws.RestartPolicy(max_network=3, max_quick=3, quick_window_s=10, clock=lambda: now[0])
    assert p.on_end() == ("restart", 0.0)
    p.on_error("network")
    assert p.on_end() == ("restart", 0.5)
    p.on_error("network")
    assert p.on_end() == ("restart", 1.0)
    p.on_result()                                      # a result resets the back-off
    p.on_error("network")
    assert p.on_end() == ("restart", 0.5)
    p.on_error("not-allowed")
    assert p.on_end() == ("fail", "not-allowed")
    q = ws.RestartPolicy(max_quick=3, quick_window_s=10, clock=lambda: now[0])
    assert [q.on_end()[0] for _ in range(4)] == ["restart"] * 3 + ["fail"]   # restart loop
    r = ws.RestartPolicy(max_quick=3, quick_window_s=10, clock=lambda: now[0])
    for _ in range(6):
        now[0] += 11                                   # slow ends never count as a loop
        assert r.on_end()[0] == "restart"


# ======================================================================== process cleanup
def test_browser_crash_fails_sessions_and_relaunches(host):
    s = ws.WebSpeechSession("en-US", host=host)
    s.start()
    b = FakeBrowser.made[0]
    b.final(first_sid(b), [("kept words", 0.9)])
    assert wait_for(lambda: s.segments)
    b.crash()
    assert wait_for(lambda: s._done.is_set(), timeout=4)
    assert s.error_kind == "browser-exited"
    assert s.finish(timeout=0.2) == "kept words"
    s2 = ws.WebSpeechSession("en-US", host=host)
    s2.start()                                         # a new browser is launched
    assert len(FakeBrowser.made) == 2 and host.launches == 2
    s2.abort()


def test_shutdown_kills_browser_and_thread(host):
    s = ws.WebSpeechSession("en-US", host=host)
    s.start()
    b = FakeBrowser.made[0]
    t = host._thread
    host.shutdown()
    assert b.killed and not b.alive()
    assert not t.is_alive()
    assert host.proc is None and host.closed
    with pytest.raises(ws.WebSpeechUnavailable):
        ws.WebSpeechSession("en-US", host=host).start()


def test_idle_shutdown(tmp_path):
    FakeBrowser.made = []
    h = ws.WebSpeechHost(launcher=lambda url: FakeBrowser(url), find=lambda: None, profile=tmp_path / "p",
                         idle_shutdown_s=0.5)
    try:
        s = ws.WebSpeechSession("en-US", host=h)
        s.start()
        s.abort()
        assert wait_for(lambda: FakeBrowser.made[0].killed, timeout=4)
        assert h.proc is None
    finally:
        h.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
def test_job_object_kills_child():
    import psutil
    job = ws._Job()
    assert job.handle is not None
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert job.assign(p)
        job.kill_all()
        p.wait(10)
        assert not psutil.pid_exists(p.pid) or psutil.Process(p.pid).status() == psutil.STATUS_ZOMBIE
    finally:
        if p.poll() is None:
            p.kill()
        job.close()


# ======================================================================== alternatives
def test_choose_alternative_prefers_dictionary_words():
    alts = [{"text": "call zeb a d", "confidence": 0.82}, {"text": "call Zebadee", "confidence": 0.7},
            {"text": "cool Zebadee", "confidence": 0.3}]
    assert ws.choose_alternative(alts, ["Zebadee"])["text"] == "call Zebadee"
    assert ws.choose_alternative(alts, [])["text"] == "call zeb a d"            # no dictionary: top
    assert ws.choose_alternative(alts, ["Marmalade"])["text"] == "call zeb a d"  # no hits anywhere: top
    far = [{"text": "open the door", "confidence": 0.95}, {"text": "open the Dorado", "confidence": 0.4}]
    assert ws.choose_alternative(far, ["Dorado"])["text"] == "open the door"    # much less confident
    unknown = [{"text": "open the door", "confidence": 0}, {"text": "open the Dorado", "confidence": 0}]
    assert ws.choose_alternative(unknown, ["Dorado"])["text"] == "open the Dorado"
    assert ws.choose_alternative([{"text": " ", "confidence": 1}], ["x"]) is None
    assert ws.vocab_hits("message quill feather now", ["Quillfeather"]) == 0
    assert ws.vocab_hits("message quillfeather now", ["Quill Feather"]) == 1
    assert ws.vocab_hits("Quill-Feather!", ["quill feather"]) == 1


def test_session_uses_alternatives(host):
    s = ws.WebSpeechSession("en-US", host=host, phrases=["Zebadee"])
    s.start()
    b = FakeBrowser.made[0]
    b.on_stop = lambda br, m: br.final(m["id"], [("text zeb a dee", 0.8), ("text Zebadee", 0.75)])
    assert s.finish() == "text Zebadee"


# ======================================================================== service wiring
class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
async def svc_env(monkeypatch, tmp_path):
    from connor import secrets
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    FakeBrowser.made = []
    h = Hub()
    h.bind_loop(asyncio.get_running_loop())
    events: list = []
    h.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d, default=str)))))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False},
               "stt": {"engine": "webspeech", "custom_words": ["Zebadee", "Quillfeather"],
                       "custom_words_auto": False}})
    svc = vs.create(FakeCore(h, st))
    svc.hotkeys.start = lambda b: None
    whisper_loads = []
    svc._start_whisper_load = lambda: whisper_loads.append(1)
    browser: dict = {}
    svc.webspeech = ws.WebSpeechHost(launcher=lambda url: browser.setdefault("b", FakeBrowser(url)),
                                     find=lambda: None, profile=tmp_path / "profile")
    agent: list = []

    async def on_utt(text, meta):
        agent.append((text, meta))
    svc.on_utterance(on_utt)
    await svc.start()
    env = types.SimpleNamespace(svc=svc, hub=h, st=st, events=events, agent=agent, browser=browser,
                                whisper_loads=whisper_loads)
    yield env
    await svc.stop()


async def until(pred, timeout=5.0):
    t = time.monotonic() + timeout
    while time.monotonic() < t:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
async def test_service_selects_webspeech_and_post_corrects(svc_env):
    env = svc_env
    svc = env.svc
    assert svc._effective_engine() == "webspeech"
    assert env.whisper_loads == []                               # no GPU model for the browser engine
    assert await until(lambda: "b" in env.browser)               # warmed up at start
    assert env.hub.state["stt_ready"] is True
    b = env.browser["b"]
    # recognizer alternatives + the dictionary's near-miss correction (spelling / sound-alike)
    b.on_stop = lambda br, m: br.final(m["id"], [("message quill feather and Zebadie", 0.8),
                                                 ("message quill feather and Zeb a die", 0.7)])
    text, engine = await svc._transcribe("webspeech", np.zeros(SR, np.float32))
    assert engine == "webspeech"
    assert text == "message Quillfeather and Zebadee"
    st = env.hub.handlers["webspeech.status"]({}, None)
    assert st["selected"] and st["running"] and st["language"] == "en-US" and "cloud" in st["note"]


@pytest.mark.asyncio
async def test_service_ptt_streams_and_emits_partials(svc_env, monkeypatch):
    env = svc_env
    svc = env.svc
    from connor.voice import service as vs

    class Mic:
        def __init__(self, device, on_chunk=None, max_seconds=60, on_limit=None, **kw):
            self.on_chunk = on_chunk

        def start(self):
            self.on_chunk(tone(SR // 2))

        def stop(self):
            return np.zeros(SR // 2, np.float32)
    monkeypatch.setattr(vs, "MicCapture", Mic)
    svc.ptt_start()
    assert await until(lambda: svc._ptt is not None)
    assert await until(lambda: "b" in env.browser and env.browser["b"].starts())
    b = env.browser["b"]
    sid = b.starts()[-1]["id"]
    assert await until(lambda: b.audio.get(sid) == SR // 2)
    await asyncio.to_thread(b.interim, sid, "what time")
    assert await until(lambda: any(t == "stt.partial" and d["text"] == "what time" for t, d in env.events))
    b.on_stop = lambda br, m: br.final(m["id"], [("what time is it", 0.9)])
    svc.ptt_stop()
    assert await until(lambda: env.agent)
    assert env.agent[0][0] == "what time is it" and env.agent[0][1]["engine"] == "webspeech"
    assert any(t == "stt.final" and d["engine"] == "webspeech" for t, d in env.events)


@pytest.mark.asyncio
async def test_service_falls_back_to_whisper_when_browser_fails(svc_env):
    env = svc_env
    svc = env.svc
    b = await asyncio.to_thread(lambda: (wait_for(lambda: "b" in env.browser), env.browser["b"])[1])

    def fatal(br, m):
        br.error(m["id"], "not-allowed")
    b.on_stop = fatal
    calls = []

    async def no_whisper():
        calls.append(1)
        return None
    svc._ensure_whisper = no_whisper
    text, engine = await svc._transcribe("webspeech", np.zeros(SR, np.float32))
    assert (text, engine) == ("", "whisper") and calls == [1]
    assert any(t == "notify" and "Browser speech engine failed" in d.get("title", "") for t, d in env.events)


@pytest.mark.asyncio
async def test_missing_browser_falls_back(svc_env):
    env = svc_env
    svc = env.svc
    svc.webspeech = ws.WebSpeechHost(find=lambda: None)          # real lookup: nothing installed
    assert svc._effective_engine() == "whisper"
    await svc._engine_fallback_notice()
    assert any(t == "notify" and "not installed" in d.get("title", "") for t, d in env.events)
    st = env.hub.handlers["webspeech.status"]({}, None)
    assert st["installed"] is False


@pytest.mark.asyncio
async def test_engine_switch_closes_browser(svc_env):
    env = svc_env
    assert await until(lambda: "b" in env.browser)
    b = env.browser["b"]
    assert await until(lambda: env.svc.webspeech.running)
    env.st.update({"stt": {"engine": "whisper"}})
    assert await until(lambda: b.killed)


# ======================================================================== voice activation stream
class FakeSession:
    made: list = []

    def __init__(self, on_partial):
        self.on_partial, self.pushed, self.started, self.aborted = on_partial, [], False, False
        self.result = ""
        FakeSession.made.append(self)

    def push(self, a):
        self.pushed.append(len(a))

    def start(self):
        self.started = True

    def finish(self, timeout=6.0):
        return self.result

    def abort(self):
        self.aborted = True


def test_stream_segments_partials_and_echo():
    FakeSession.made = []
    out = []
    stt = types.SimpleNamespace(barge_in=True, min_speech_ms=250, continuous_idle_off_s=0,
                                endpoint_silence_ms=700, max_utterance_s=30, barge_in_sensitivity=0.5)
    s = ws.WebSpeechStream(stt, FakeSession, lambda t, f: out.append((t, f)), mic_factory=None,
                           is_echo=lambda t: t == "connor said this", vad_factory=lambda: None,
                           run=lambda fn: fn())
    info = types.SimpleNamespace(check_echo=False)
    # a normal segment: preroll + audio streamed, partials + final delivered
    s._seg_start(np.zeros(320, np.float32), False)
    sess = FakeSession.made[-1]
    assert sess.started and sess.pushed == [320]
    s._seg_audio(np.zeros(512, np.float32))
    sess.on_partial("hey there")
    sess.result = "hey there friend"
    s._utterance(info)
    assert out == [("hey there", False), ("hey there friend", True)]
    # segment that began while Connor spoke: no partials, echo dropped at the end
    out.clear()
    s._seg_start(np.zeros(320, np.float32), True)
    sess = FakeSession.made[-1]
    assert sess.on_partial is None
    sess.result = "connor said this"
    s._utterance(types.SimpleNamespace(check_echo=True))
    assert out == []
    # discarded segment: session aborted, nothing delivered
    s._seg_start(np.zeros(320, np.float32), False)
    s._discard("short")
    assert FakeSession.made[-1].aborted and out == []


@pytest.mark.asyncio
async def test_wake_mode_gates_webspeech_text(svc_env):
    """Voice activation on the browser engine: the stream feeds ingest_transcript; nothing said
    before the wake word reaches the agent, events or logs; post-wake text is post-corrected."""
    env = svc_env
    svc = env.svc
    sessions = []

    class Sess(FakeSession):
        def __init__(self, on_partial):
            super().__init__(on_partial)
            sessions.append(self)
    svc._stream_session = lambda engine, on_partial=None: Sess(on_partial)
    svc.mic_factory = lambda feed: types.SimpleNamespace(start=lambda: None, stop=lambda: None)
    env.st.update({"hotkeys": {"talk_mode": "wake"}})
    assert await until(lambda: svc.wake.running)
    stream = svc.wake.listener
    assert isinstance(stream, ws.WebSpeechStream)
    stream._run = lambda fn: fn()
    info = types.SimpleNamespace(check_echo=False)
    # 1) chatter without the wake word
    stream._seg_start(np.zeros(320, np.float32), False)
    sessions[-1].on_partial("lighthouse marmalade")
    sessions[-1].result = "lighthouse marmalade velvet"
    stream._utterance(info)
    # 2) wake word + request in one breath, with a dictionary near-miss
    stream._seg_start(np.zeros(320, np.float32), False)
    sessions[-1].on_partial("quartz Connor message")
    sessions[-1].result = "quartz Connor message Zebadie"
    stream._utterance(info)
    assert await until(lambda: env.agent)
    await asyncio.sleep(0.05)
    assert [a[0] for a in env.agent] == ["message Zebadee"]
    blob = json.dumps(env.events)
    for private in ("lighthouse", "marmalade", "velvet", "quartz"):
        assert private not in blob


def test_wake_mode_blocked_message_allows_browser_engine():
    from connor.voice.wake_mode import BLOCKED_MSG
    assert "browser engine" in BLOCKED_MSG


def test_install_helpers(tmp_path):
    import zipfile
    from connor.voice import webspeech_install as wi
    with pytest.raises(wi.InstallError):
        wi._check_url("http://storage.googleapis.com/x.zip")
    with pytest.raises(wi.InstallError):
        wi._check_url("https://example.com/x.zip")
    wi._check_url("https://storage.googleapis.com/chrome-for-testing-public/1/win64/chrome-win64.zip")
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("chrome-win64/chrome.exe", b"x")
    md5 = wi.file_md5_b64(z)
    wi.verify(z, z.stat().st_size, md5)
    with pytest.raises(wi.InstallError, match="size"):
        wi.verify(z, 1, md5)
    with pytest.raises(wi.InstallError, match="MD5"):
        wi.verify(z, z.stat().st_size, "AAAA")
    wi.safe_extract(z, tmp_path / "out")
    assert (tmp_path / "out" / "chrome-win64" / "chrome.exe").read_bytes() == b"x"
    with pytest.raises(wi.InstallError):
        wi.safe_extract(z, tmp_path / "out")                    # target must be new and empty
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as f:
        f.writestr("../escape.txt", b"x")
    with pytest.raises(wi.InstallError, match="unsafe"):
        wi.safe_extract(evil, tmp_path / "out2")
    assert not (tmp_path / "escape.txt").exists()
