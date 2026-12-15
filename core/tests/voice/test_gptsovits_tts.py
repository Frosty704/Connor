"""GPT-SoVITS as a speaking voice, against a small stand-in for api_v2.py (fake_api_v2.py): the process is real, started
hidden in a job object on loopback, and every request is a real HTTP request. No model, no GPU, no real install."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from connor import paths
from connor.voice import gptsovits_install as gi
from connor.voice import tts_gptsovits as tg
from connor.voice.tts_base import TTSError, TTSOptions
from connor.voice.voicepack import VoicePack

FAKE = Path(__file__).with_name("fake_api_v2.py")
GPU = {"name": "Test card", "vram_mb": 16000, "cc": 8}
REF_TEXT = "The words in the reference clip."


class Stand(tg.GsvServer):
    """The real server class, running the stand-in in place of api_v2.py."""

    def __init__(self, *a, mode="ok", **k):
        super().__init__(*a, **k)
        self.mode = mode

    def argv(self):
        return [sys.executable, str(FAKE), str(self.port), self.mode]


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def make_install(tmp_path: Path) -> Path:
    folder = tmp_path / "install"
    pkg = folder / gi.PACKAGE
    for rel in gi.REQUIRED:
        f = pkg / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    (folder / gi.MARKER).write_text(json.dumps({"package": gi.PACKAGE, "version": "v2Pro"}), encoding="utf-8")
    return folder


def make_pack(tmp_path: Path, vid: str, **over) -> VoicePack:
    d = tmp_path / "voices" / f"{vid}.connorvoice"
    d.mkdir(parents=True, exist_ok=True)
    for n, b in (("gpt.ckpt", b"g" + vid.encode()), ("sovits.pth", b"s" + vid.encode()), ("ref.wav", b"r")):
        (d / n).write_bytes(b)
    manifest = {"gptsovits": {"gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth", "text_lang": "en",
                              "reference": {"audio": "ref.wav", "text": REF_TEXT, "lang": "en"}}}
    return VoicePack(id=vid, name=vid.title(), engine=over.pop("engine", "gptsovits"), path=d, manifest=manifest, **over)


class Rig:
    """One provider, its install, its voices, the settings it reads and the log the stand-in writes."""

    def __init__(self, tmp_path: Path, monkeypatch, mode: str = "ok"):
        self.tmp = tmp_path
        self.install = make_install(tmp_path)
        self.packs = {v: make_pack(tmp_path, v) for v in ("alpha", "beta")}
        self.s = {"in_vr": True, "vr": False, "chosen": True, "voice": "alpha"}
        self.clock = Clock()
        self.made: list[Stand] = []
        self.log = tmp_path / "requests.jsonl"
        self.mode = mode
        monkeypatch.setenv("FAKE_GSV_LOG", str(self.log))
        monkeypatch.setenv("FAKE_GSV_DELAY", "0.05")
        self.changes = 0

        def make(pkg, cfg, work):
            srv = Stand(pkg, cfg, work, mode=self.mode)
            self.made.append(srv)
            return srv
        self.p = tg.GptSovitsTTS(
            folder=lambda: str(self.install), chosen=lambda: self.s["chosen"], chosen_voice=lambda: self.s["voice"],
            in_vr_allowed=lambda: self.s["in_vr"], vr_connected=lambda: self.s["vr"], work=tmp_path / "work",
            get_voice=lambda vid: self.packs.get(vid), list_packs=lambda: list(self.packs.values()), make_server=make,
            gpu=lambda: GPU, clock=self.clock)

    async def up(self):
        self.p.warm()
        assert self.p.loading
        await self.p._starting
        assert self.p.available(), self.p.unavailable_reason
        return self.p

    async def say(self, text="Hello there.", voice="alpha") -> bytes:
        return b"".join([c async for c in self.p.synthesize_stream(text, voice, TTSOptions())])

    def requests(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def posts(self) -> list[dict]:
        return [r["body"] for r in self.requests() if r.get("method") == "POST"]

    def gets(self) -> list[tuple[str, str]]:
        return [(r["path"], r["weights_path"]) for r in self.requests() if r.get("method") == "GET"]


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    yield r
    await r.p.close()


def alive(pid: int) -> bool:
    return psutil.pid_exists(pid)


async def gone(pid: int, secs: float = 5.0) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not alive(pid)


# ------------------------------------------------------------------ pure pieces
def test_pick_cores_spreads_over_the_allowed_ones_and_never_more_than_asked():
    assert tg.pick_cores(list(range(16)), 4) == [0, 4, 8, 12]
    assert tg.pick_cores(list(range(8)), 4) == [0, 2, 4, 6]
    assert tg.pick_cores([3, 1, 2], 4) == [1, 2, 3]
    assert len(tg.pick_cores(list(range(64)), 4)) == 4
    assert tg.pick_cores([5, 9, 7, 6, 8, 10, 11], 4) == [5, 6, 7, 8]


def test_the_environment_caps_threads_and_keeps_everything_out_of_the_install(tmp_path, monkeypatch):
    monkeypatch.setenv("CONNOR_SECRET_THING", "x")
    monkeypatch.setenv("MY_API_KEY", "x")
    pkg, work = tmp_path / "pkg", tmp_path / "work"
    env = tg.child_env(pkg, work)
    for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        assert env[k] == "4"
    assert env["PATH"].startswith(str(pkg / "runtime"))
    assert env["PYTHONIOENCODING"] == "utf-8" and env["HF_HUB_OFFLINE"] == "1"
    for k in ("TEMP", "TMP", "TMPDIR", "HF_HOME", "GRADIO_TEMP_DIR", "MODELSCOPE_CACHE", "XDG_CACHE_HOME", "NUMBA_CACHE_DIR"):
        assert Path(env[k]).is_relative_to(work), k
    assert "CONNOR_SECRET_THING" not in env and "MY_API_KEY" not in env
    assert tg.child_env(pkg, work, threads=2)["OMP_NUM_THREADS"] == "2"


def test_the_command_line_is_api_v2_on_loopback_and_never_the_web_ui(tmp_path):
    s = tg.GsvServer(tmp_path / "pkg", tmp_path / "cfg.yaml", tmp_path / "work")
    s.port = 5555
    a = s.argv()
    assert a[0] == str(tmp_path / "pkg" / "runtime" / "python.exe")
    assert a[1:6] == ["-I", "-B", "-X", "utf8", "api_v2.py"]
    assert a[a.index("-a") + 1] == "127.0.0.1" and a[a.index("-p") + 1] == "5555" and a[a.index("-c") + 1] == str(tmp_path / "cfg.yaml")
    joined = " ".join(a).lower()
    assert "webui" not in joined and "share" not in joined and "0.0.0.0" not in joined
    assert s.base == "http://127.0.0.1:5555"


def test_the_config_names_the_gpu_and_the_voice_weights(tmp_path):
    yaml = pytest.importorskip("yaml")
    gpt, sov = tmp_path / "a b" / "gpt.ckpt", tmp_path / "a b" / "sovits.pth"
    cfg = yaml.safe_load(tg.config_text(tmp_path / "pkg", gpt, sov))
    c = cfg["custom"]
    assert c["device"] == "cuda" and c["is_half"] is True and c["version"] == "v2Pro"
    assert c["t2s_weights_path"] == str(gpt) and c["vits_weights_path"] == str(sov)
    plain = yaml.safe_load(tg.config_text(tmp_path / "pkg", None, None))["custom"]
    assert plain["t2s_weights_path"].endswith("s1v3.ckpt") and plain["vits_weights_path"].endswith("s2Gv2Pro.pth")
    assert not Path(plain["t2s_weights_path"]).is_absolute()


# ------------------------------------------------------------------ the process, for real, with the stand-in
def stand(tmp_path, mode="ok"):
    (tmp_path / "pkg").mkdir(exist_ok=True)                   # the server's working folder
    return Stand(tmp_path / "pkg", tmp_path / "cfg.yaml", tmp_path / "work", mode=mode)


def test_a_real_process_loads_answers_is_limited_and_stops(tmp_path):
    s = stand(tmp_path)
    s.start(threading.Event())
    try:
        assert s.alive and s.job is not None and s._ready()
        p = psutil.Process(s.proc.pid)
        assert 1 <= len(p.cpu_affinity()) <= 4
        assert p.nice() == psutil.BELOW_NORMAL_PRIORITY_CLASS
        socks = [c for q in [p, *p.children(recursive=True)] for c in q.net_connections(kind="inet")      # (the venv's python is a launcher)
                 if c.status == psutil.CONN_LISTEN]
        assert socks and all(c.laddr.ip == "127.0.0.1" for c in socks)
        assert (tmp_path / "work" / "tmp").is_dir()
    finally:
        s.stop()
    assert not s.alive and s.proc is None


def test_a_process_that_dies_while_loading_says_so(tmp_path):
    s = stand(tmp_path, "die")
    with pytest.raises(RuntimeError, match="stopped while it was loading"):
        s.start(threading.Event())
    assert s.proc is None


def test_a_server_that_is_never_ready_is_killed(tmp_path):
    s = stand(tmp_path, "never_ready")
    with pytest.raises(RuntimeError, match="too long"):
        s.start(threading.Event(), timeout=1.0)
    assert s.proc is None


def test_a_load_can_be_cancelled(tmp_path):
    s = stand(tmp_path, "never_ready")
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    with pytest.raises(RuntimeError, match="cancelled"):
        s.start(stop)
    assert s.proc is None


def test_it_ends_with_its_parent(tmp_path):
    """Killed outright, as a crash would: the job object takes the server along."""
    code = (f"import sys,threading,time\nsys.path[:0]={[str(paths.CORE), str(Path(__file__).parent)]!r}\n"
            "from test_gptsovits_tts import stand\nfrom pathlib import Path\n"
            f"s=stand(Path({str(tmp_path)!r}))\ns.start(threading.Event())\nprint(s.proc.pid,flush=True)\ntime.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        pid = int(p.stdout.readline())
        assert psutil.pid_exists(pid)
    finally:
        p.kill()
        p.wait()
    for _ in range(50):
        if not psutil.pid_exists(pid):
            break
        time.sleep(0.1)
    assert not psutil.pid_exists(pid)


# ------------------------------------------------------------------ what can speak, and when
async def test_nothing_starts_until_it_is_wanted_and_the_reason_says_what_it_waits_for(rig):
    p = rig.p
    assert not p.available() and p.unavailable_reason == tg.STANDBY and not rig.made
    p.warm()
    assert p.loading and not p.available() and p.unavailable_reason == tg.LOADING      # the fallback speaks meanwhile
    await p._starting
    assert p.available() and p.unavailable_reason == "" and len(rig.made) == 1
    p.warm()                                                                           # already up: nothing more
    assert len(rig.made) == 1


async def test_two_wakes_while_it_loads_start_one_server(rig):
    rig.p.warm()
    rig.p.warm()
    await rig.p._starting
    assert len(rig.made) == 1


async def test_not_installed_no_card_and_no_voice_each_say_so_and_start_nothing(rig, tmp_path):
    p = rig.p
    rig.install = tmp_path / "empty"
    rig.install.mkdir()
    p.warm()
    assert not rig.made and not p.available() and p.unavailable_reason == tg.NOT_INSTALLED
    rig.install = make_install(tmp_path / "second")
    p._gpu = lambda: None
    p.warm()
    assert not rig.made and p.unavailable_reason == tg.NO_GPU
    p._gpu = lambda: GPU
    with pytest.raises(TTSError) as e:
        async for _ in p.synthesize_stream("Hi there.", "alpha", TTSOptions()):
            pass
    assert e.value.kind == "config"                       # not started: the speech engine moves to the next voice


async def test_a_pointed_at_folder_that_is_not_an_install_is_not_installed(rig, tmp_path):
    rig.install = tmp_path
    assert not rig.p.installed() and rig.p.unavailable_reason == tg.NOT_INSTALLED


# ------------------------------------------------------------------ speaking
async def test_a_sentence_goes_out_with_the_fields_the_benchmark_used_and_comes_back_as_pcm(rig):
    await rig.up()
    pcm = await rig.say("Hello there.")
    assert rig.posts() == [{
        "text": "Hello there.", "text_lang": "en", "ref_audio_path": str(rig.packs["alpha"].path / "ref.wav"),
        "prompt_text": REF_TEXT, "prompt_lang": "en", "text_split_method": "cut5", "batch_size": 1, "media_type": "wav",
        "streaming_mode": 2, "parallel_infer": False}]
    assert len(pcm) == 2 * int(32000 * 0.3 * 2) and len(pcm) % 2 == 0 and pcm[:2] == b"\x01\x02"
    assert rig.p.sample_rate == 32000


async def test_the_sample_rate_is_the_one_in_the_stream_header_and_odd_chunks_lose_nothing(rig, monkeypatch):
    monkeypatch.setenv("FAKE_GSV_RATE", "24000")
    monkeypatch.setenv("FAKE_GSV_CHUNK", "1001")
    await rig.up()
    pcm = await rig.say("One two three.")
    assert rig.p.sample_rate == 24000 and len(pcm) == 2 * int(24000 * 0.3 * 3)
    assert set(pcm[i:i + 2] for i in range(0, len(pcm), 2)) == {b"\x01\x02"}           # no byte slipped between samples


async def test_text_goes_through_gsv_text_one_request_per_piece_with_a_short_silence_between(rig):
    await rig.up()
    pcm = await rig.say("It's 3:18 AM and 72 degrees.")
    assert [b["text"] for b in rig.posts()] == ["It's three eighteen in the morning.", "It's seventy two degrees."]
    first, gap = 2 * int(32000 * 0.3 * 6), 2 * int(32000 * tg.PIECE_GAP_S)
    assert len(pcm) == first + gap + 2 * int(32000 * 0.3 * 4)
    assert pcm[first:first + gap] == b"\x00" * gap and pcm[first + gap:first + gap + 2] == b"\x01\x02"


async def test_a_voice_that_is_loaded_is_not_set_again_and_a_changed_one_is(rig):
    await rig.up()
    await rig.say("Hi there.")
    assert rig.gets() == []                                       # the server started with this voice's weights
    cfg = (rig.tmp / "work" / "tts_infer.yaml").read_text(encoding="utf-8")
    assert json.dumps(str(rig.packs["alpha"].path / "gpt.ckpt")) in cfg
    await rig.say("Hi there.", "beta")
    b = rig.packs["beta"].path
    assert rig.gets() == [("/set_gpt_weights", str(b / "gpt.ckpt")), ("/set_sovits_weights", str(b / "sovits.pth"))]
    assert [p["ref_audio_path"] for p in rig.posts()][-1] == str(b / "ref.wav") and rig.posts()[-1]["prompt_text"] == REF_TEXT
    await rig.say("Hi there.", "beta")
    assert len(rig.gets()) == 2                                    # still beta's
    await rig.say("Hi there.", "alpha")
    a = rig.packs["alpha"].path
    assert rig.gets()[2:] == [("/set_gpt_weights", str(a / "gpt.ckpt")), ("/set_sovits_weights", str(a / "sovits.pth"))]
    assert rig.p.last_switch_s is not None and rig.p.status()["voice"] == "alpha"
    (a / "gpt.ckpt").write_bytes(b"a different file entirely")     # the same voice, replaced by an import
    await rig.say("Hi there.", "alpha")
    assert len(rig.gets()) == 6


async def test_a_voice_the_server_cant_load_is_an_error_not_a_crash(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="bad_weights")
    try:
        await r.up()
        with pytest.raises(TTSError, match="couldn't load that voice"):
            await r.say("Hi there.", "beta")
        assert r.p.status()["voice"] == "" and r.p.available() and not r.p.error       # the server is fine, the voice isn't
    finally:
        await r.p.close()


@pytest.mark.parametrize("what", ["gone", "problem", "other_engine", "files"])
async def test_a_voice_that_is_missing_broken_or_not_for_this_engine_is_refused_in_plain_words(rig, what):
    await rig.up()
    if what == "problem":
        rig.packs["beta"] = make_pack(rig.tmp, "beta", problem="This voice's file doesn't match its checksum.")
    elif what == "other_engine":
        rig.packs["beta"] = make_pack(rig.tmp, "beta", engine="pocket")
    elif what == "files":
        (rig.packs["beta"].path / "sovits.pth").unlink()
    voice = "nobody" if what == "gone" else "beta"
    with pytest.raises(TTSError) as e:
        await rig.say("Hi there.", voice)
    assert e.value.kind == "config" and rig.posts() == [] and rig.gets() == []
    assert not any(c in str(e.value) for c in ("\\", "/", ".pth", ".ckpt", "Traceback"))         # never a path or a file name
    assert rig.p.available()                                                                  # and the engine carries on


async def test_the_server_refusing_a_sentence_is_one_failed_sentence_not_a_dead_engine(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="bad_tts")
    try:
        await r.up()
        with pytest.raises(TTSError, match="couldn't speak that") as e:
            await r.say()
        assert e.value.kind == "other" and r.p.available() and not r.p.error
    finally:
        await r.p.close()


async def test_a_stream_that_is_not_audio_is_refused(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="garbage")
    try:
        await r.up()
        with pytest.raises(TTSError, match="isn't audio"):
            await r.say()
    finally:
        await r.p.close()


async def test_a_server_that_dies_mid_sentence_fails_that_sentence_and_is_retried_after_five_minutes(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="crash_mid_stream")
    try:
        await r.up()
        pid = r.made[0].proc.pid
        with pytest.raises(TTSError, match="stopped responding") as e:
            await r.say("A fairly long sentence with plenty of words in it.")
        assert e.value.kind == "other"
        assert not r.p.available() and r.p.error == "GPT-SoVITS stopped responding."
        assert r.p.unavailable_reason == "GPT-SoVITS stopped responding."
        assert await gone(pid)
        r.p.warm()                                                    # inside the wait: nothing starts
        assert len(r.made) == 1
        r.clock.t += tg.RETRY_S - 1
        await r.p.tick()
        assert len(r.made) == 1
        r.clock.t += 2
        r.mode = "ok"
        await r.p.tick()                                              # chosen, failed, the wait is over: it starts again
        await r.p._starting
        assert len(r.made) == 2 and r.p.available()
    finally:
        await r.p.close()


async def test_a_changed_setting_forgets_a_failure(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="crash_mid_stream")
    try:
        await r.up()
        with pytest.raises(TTSError):
            await r.say("A fairly long sentence with plenty of words in it.")
        r.mode = "ok"
        r.p.reset()
        r.p.warm()
        await r.p._starting
        assert r.p.available() and r.p.error == ""
    finally:
        await r.p.close()


async def test_a_server_that_does_not_start_is_a_failure_with_a_sentence_and_nothing_left_running(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="die")
    try:
        r.p.warm()
        await r.p._starting
        assert not r.p.available() and "stopped while it was loading" in r.p.error and r.p.status()["loaded"] is False
        assert r.made[0].proc is None
    finally:
        await r.p.close()


async def test_stopping_the_server_while_it_loads_is_not_a_failure(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="never_ready")
    try:
        r.p.warm()
        await asyncio.sleep(0.4)
        await r.p.stop_server("test")
        assert r.p.error == "" and not r.p.loading and r.made[0].proc is None
    finally:
        await r.p.close()


async def test_cancelling_a_sentence_closes_the_connection_and_the_next_one_speaks(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="slow")
    try:
        await r.up()
        gen = r.p.synthesize_stream("One two three four five six seven eight nine ten.", "alpha", TTSOptions())
        await gen.__anext__()
        await gen.aclose()
        for _ in range(60):
            if {"event": "client_gone"} in r.requests():
                break
            await asyncio.sleep(0.05)
        assert {"event": "client_gone"} in r.requests()                # the stand-in saw the client leave
        assert r.p.available() and not r.p.error
        assert len(await r.say("Hi.")) > 0 and r.p._busy == 0
    finally:
        await r.p.close()


async def test_a_cancelled_task_stops_the_request_too(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="slow")
    try:
        await r.up()
        got = asyncio.Event()

        async def consume():
            async for _ in r.p.synthesize_stream("One two three four five six seven eight nine ten.", "alpha", TTSOptions()):
                got.set()
        t = asyncio.create_task(consume())
        await asyncio.wait_for(got.wait(), 5)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        for _ in range(60):
            if {"event": "client_gone"} in r.requests():
                break
            await asyncio.sleep(0.05)
        assert {"event": "client_gone"} in r.requests() and r.p._busy == 0 and not r.p.error
    finally:
        await r.p.close()


async def test_requests_do_not_overlap(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, mode="slow")
    try:
        await r.up()
        order = []

        async def one(tag):
            async for _ in r.p.synthesize_stream("Hi.", "alpha", TTSOptions()):
                order.append(tag)
        await asyncio.gather(one("a"), one("b"))
        assert order == sorted(order)                                  # all of one, then all of the other
    finally:
        await r.p.close()


# ------------------------------------------------------------------ VR, idle, shutdown
async def test_in_vr_is_allowed_by_default_and_speaking_goes_on_while_steamvr_is_connected(rig):
    await rig.up()
    rig.s["vr"] = True                                              # tts.gptsovits_in_vr is true: the default
    assert rig.p.available() and not rig.p.vr_blocked()
    await rig.p.tick()
    assert rig.p.ready and len(await rig.say("Hi.")) > 0


async def test_with_in_vr_off_steamvr_makes_it_unavailable_stops_the_server_and_it_comes_back_after(rig):
    await rig.up()
    pid = rig.made[0].proc.pid
    rig.s.update(in_vr=False, vr=True)
    assert not rig.p.available() and rig.p.unavailable_reason == tg.IN_VR and rig.p.status()["vr_blocked"] is True
    await rig.p.tick()
    assert not rig.p.ready and await gone(pid)                       # the video memory goes back
    rig.p.warm()
    assert len(rig.made) == 1                                        # and it doesn't start again in VR
    with pytest.raises(TTSError) as e:
        await rig.say()
    assert e.value.kind == "config" and "SteamVR" in str(e.value)
    rig.s["vr"] = False                                              # SteamVR closed
    await rig.p.tick()
    await rig.p._starting
    assert rig.p.available() and len(rig.made) == 2


async def test_in_vr_off_with_steamvr_not_running_changes_nothing(rig):
    await rig.up()
    rig.s["in_vr"] = False
    assert rig.p.available() and not rig.p.vr_blocked()


async def test_it_stops_after_ten_minutes_without_speech_and_not_while_speaking(rig):
    await rig.up()
    pid = rig.made[0].proc.pid
    rig.clock.t += tg.IDLE_STOP_S - 5
    await rig.p.tick()
    assert rig.p.ready
    rig.clock.t += 10
    rig.p._busy = 1
    await rig.p.tick()
    assert rig.p.ready                                               # a sentence is being spoken
    rig.p._busy = 0
    await rig.p.tick()
    assert not rig.p.ready and await gone(pid)
    assert rig.p.error == ""                                         # an idle stop is not a failure
    await rig.p.tick()
    assert len(rig.made) == 1                                        # and it doesn't come back by itself
    rig.p.warm()                                                     # a reply, or the talk key
    await rig.p._starting
    assert rig.p.available() and len(rig.made) == 2


async def test_speaking_counts_as_use_so_the_idle_time_restarts(rig):
    await rig.up()
    rig.clock.t += tg.IDLE_STOP_S - 5
    await rig.say("Hi.")
    rig.clock.t += 10
    await rig.p.tick()
    assert rig.p.ready


async def test_closing_it_ends_the_process(rig):
    await rig.up()
    pid = rig.made[0].proc.pid
    await rig.p.close()
    assert await gone(pid) and not rig.p.ready
    await rig.p.close()                                               # twice is fine


async def test_try_waits_for_the_load_and_says_whether_it_can_speak(rig):
    assert await rig.p.ensure_ready(timeout=30) is True and rig.p.available()


async def test_nothing_is_written_into_the_install_and_the_config_and_temp_files_are_in_connors_folder(rig):
    def listing():
        return sorted((str(p.relative_to(rig.install)), p.stat().st_size, p.stat().st_mtime_ns)
                      for p in rig.install.rglob("*") if p.is_file())
    before = listing()
    await rig.up()
    await rig.say("It's 3:18 AM and 72 degrees.")
    await rig.say("Hi there.", "beta")
    await rig.p.close()
    assert listing() == before
    work = rig.tmp / "work"
    assert (work / "tts_infer.yaml").is_file() and (work / "tmp").is_dir()


async def test_voices_lists_only_gptsovits_ones_with_their_problem(rig):
    rig.packs["pk"] = make_pack(rig.tmp, "pk", engine="pocket")
    rig.packs["bad"] = make_pack(rig.tmp, "bad", problem="The files are damaged.")
    got = await rig.p.list_voices()
    assert {v["id"]: v["problem"] for v in got} == {"alpha": "", "beta": "", "bad": "The files are damaged."}
    assert all(v["provider"] == "gptsovits" for v in got)


def test_the_costs_the_ui_states_are_the_ones_in_the_installer():
    assert (gi.DOWNLOAD_MB, gi.DISK_MB, gi.NEED_FREE_MB, gi.GPU_MB) == (8185, 14100, 23000, 1900)
    assert tg.IDLE_STOP_S == 600 and tg.RETRY_S == 300 and tg.THREADS == 4
