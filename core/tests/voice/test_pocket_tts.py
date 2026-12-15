"""PocketTTS against a fake worker script (tests/voice/fake_pocket_worker.py): the process, the pipe protocol,
streaming, stopping mid-sentence, crashes, idle unload, voices. No model, no pip, no network, no speaking."""
import asyncio
import json
import os
import struct
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from connor.voice import pocket_install as pi
from connor.voice import tts_pocket
from connor.voice.tts_base import TTSError, TTSOptions, TTSProvider
from connor.voice.tts_pocket import PocketTTS

FAKE = str(Path(__file__).with_name("fake_pocket_worker.py"))
OPTS = TTSOptions()


def make_install(tmp_path, monkeypatch):
    """What pocket_install.installed() looks at, in tmp_path, with tiny stand-in files."""
    models, tools = tmp_path / "models", tmp_path / "tools"
    files = tuple(pi.ModelFile(n, f"x/{n}", "a" * 40, size, "b" * 64)
                  for n, size in (("model.safetensors", 11), ("alba.safetensors", 7), ("tokenizer.json", 5)))
    monkeypatch.setattr(pi, "FILES", files)
    d = models / "pocket-tts"
    d.mkdir(parents=True)
    for f in files:
        (d / f.name).write_bytes(b"x" * f.size)
    (d / ".installed").write_text("{}")
    base = tmp_path / "basepython"
    base.mkdir()
    (base / "python.exe").write_bytes(b"")
    v = pi.venv_dir(tools)
    v.mkdir(parents=True)
    (v / "pyvenv.cfg").write_text(f"home = {base}\n")
    pi.venv_python(tools).parent.mkdir(parents=True, exist_ok=True)
    pi.venv_python(tools).write_bytes(b"")
    (pi.root_dir(tools) / "packages.json").write_text("{}")
    return models, tools


class Rig:
    def __init__(self, tmp_path, monkeypatch, **kw):
        self.tmp = tmp_path
        self.models, self.tools = make_install(tmp_path, monkeypatch)
        self.log = tmp_path / "fake.log"
        monkeypatch.setenv("FAKE_POCKET_LOG", str(self.log))
        self.spawned = 0
        self.packs: dict = {}
        real = tts_pocket._spawn_hidden

        def counting(argv, env, cwd):
            self.spawned += 1
            return real(argv, env, cwd)

        self.p = PocketTTS(models=self.models, tools=self.tools, command=[sys.executable, FAKE],
                           lookup=lambda vid: self.packs.get(vid), spawn=counting, **kw)

    def entries(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def cmds(self, op: str | None = None) -> list[dict]:
        out = [e["cmd"] for e in self.entries() if "cmd" in e]
        return [c for c in out if op is None or c.get("op") == op]

    def starts(self) -> list[dict]:
        return [e for e in self.entries() if "start" in e]

    def add_pack(self, vid: str, **kw) -> Path:
        state = self.tmp / f"{vid}.safetensors"
        state.write_bytes(b"s" * 9)
        pack = SimpleNamespace(id=vid, name=vid.title(), engine="pocket", problem="", manifest={}, path=self.tmp,
                               pocket_state=lambda state=state: state, **kw)
        self.packs[vid] = pack
        return state


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    r = Rig(tmp_path, monkeypatch)
    yield r
    await r.p.close()


async def collect(p: PocketTTS, text="Hello there.", voice="", warm=True) -> list[bytes]:
    """One sentence, spoken. The worker is loaded first (as the voice service does), because a sentence that
    arrives while there is no worker is refused so that the fallback voice can speak it: see the loading tests."""
    if warm:
        await p.warmup()
    return [c async for c in p.synthesize_stream(text, voice, OPTS)]


def tag(chunk: bytes) -> tuple[int, int]:
    return struct.unpack_from("<hh", chunk)


# ------------------------------------------------------------------ streaming
async def test_a_sentence_streams_in_order_as_int16_chunks_at_24k(rig):
    chunks = await collect(rig.p)
    assert [tag(c)[1] for c in chunks] == list(range(6))          # frame order kept
    assert {tag(c)[0] for c in chunks} == {1}                      # all from sentence 1
    assert all(len(c) == 3840 for c in chunks)                     # 1920 samples of int16
    assert rig.p.sample_rate == 24000 and rig.p.name == "pocket"
    assert rig.spawned == 1 and rig.p.loaded
    second = await collect(rig.p, "And another.")
    assert {tag(c)[0] for c in second} == {2} and rig.spawned == 1          # the same worker, the next sentence


async def test_the_first_chunk_arrives_before_the_sentence_ends(rig, monkeypatch):
    await rig.p.warmup()
    t0 = time.monotonic()
    first = None
    async for _ in rig.p.synthesize_stream("A long sentence. [60]", "", OPTS):
        first = time.monotonic() - t0
        break
    assert first is not None and first < 1.0                       # not after all 60 frames


async def test_nothing_to_say_starts_nothing(rig):
    assert await collect(rig.p, "   ", warm=False) == []
    assert rig.spawned == 0


async def test_not_installed_says_so_and_never_starts_a_process(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    p = PocketTTS(models=tmp_path / "models", tools=tmp_path / "tools", command=[sys.executable, FAKE])
    assert p.available() is False
    assert "isn't installed" in p.unavailable_reason and "Voice tab" in p.unavailable_reason
    with pytest.raises(TTSError) as e:
        await collect(p)
    assert e.value.kind == "config" and not p.loaded
    with pytest.raises(TTSError):
        await p.list_voices()


async def test_without_an_install_path_it_is_unavailable_in_tests(monkeypatch):
    """conftest: pocket_install.installed answers False unless the test passes its own folders."""
    assert PocketTTS().available() is False


# ------------------------------------------------------------------ stopping
async def test_closing_the_stream_stops_the_sentence_and_the_next_one_waits_for_it(rig, monkeypatch):
    await rig.p.warmup()
    gen = rig.p.synthesize_stream("A very long sentence. [200]", "", OPTS)
    got = [await gen.__anext__() for _ in range(2)]
    assert [tag(c)[1] for c in got] == [0, 1]
    await gen.aclose()                                             # barge-in
    t0 = time.monotonic()
    second = await collect(rig.p, "Next. [3]")
    assert time.monotonic() - t0 < 1.5                             # the stopped one ended, it didn't run its 4 s
    assert {tag(c)[0] for c in second} == {2} and len(second) == 3
    stop = rig.cmds("stop")
    assert [c["n"] for c in stop] == [1]                           # the worker was asked to stop sentence 1
    assert rig.spawned == 1                                        # and not restarted: it answered


async def test_cancelling_the_task_that_speaks_stops_it_too(rig, monkeypatch):
    """stop_now() cancels the task that is inside synthesize_stream."""
    seen = []
    await rig.p.warmup()

    async def speak():
        async for c in rig.p.synthesize_stream("A very long sentence. [200]", "", OPTS):
            seen.append(c)

    task = asyncio.create_task(speak())
    for _ in range(100):
        if len(seen) >= 2:
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        if rig.cmds("stop"):
            break
        await asyncio.sleep(0.02)
    assert [c["n"] for c in rig.cmds("stop")] == [1]
    assert len(await collect(rig.p, "After. [2]")) == 2


async def test_a_worker_that_ignores_stop_is_killed_and_started_again(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "ignore_stop")
    monkeypatch.setattr(tts_pocket, "STOP_WAIT_S", 0.3)
    await rig.p.warmup()
    gen = rig.p.synthesize_stream("A very long sentence. [300]", "", OPTS)
    await gen.__anext__()
    await gen.aclose()
    first_pid = rig.starts()[0]["start"]
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    t0 = time.monotonic()
    again = await collect(rig.p, "Next. [2]")
    assert len(again) == 2 and time.monotonic() - t0 < 5          # not the 6 s
    assert rig.spawned == 2
    assert rig.starts()[1]["start"] != first_pid
    await asyncio.sleep(0.1)
    assert await _gone(first_pid)                                  # the old one is really gone


async def _gone(pid: int, within: float = 5.0) -> bool:
    """The process has ended (a kill is asked for at once and happens a moment later)."""
    end = time.monotonic() + within
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


def _alive(pid: int) -> bool:
    import psutil
    try:
        return psutil.Process(pid).is_running() and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


# ------------------------------------------------------------------ failures
async def test_a_worker_that_cannot_load_disables_pocket_with_one_plain_sentence(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "die_on_load")
    with pytest.raises(TTSError) as e:
        await collect(rig.p)
    assert e.value.kind == "config" and "install it again" in str(e.value)
    assert rig.p.available() is False and rig.p.error == str(e.value)
    assert "Traceback" not in str(e.value) and ".py" not in str(e.value) and "exit" not in str(e.value).lower()
    # a settings change is another try
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    rig.p.reset()
    assert rig.p.available() is True and len(await collect(rig.p)) == 6


async def test_an_error_frame_on_load_disables_it_the_same_way(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "error_on_load")
    with pytest.raises(TTSError) as e:
        await collect(rig.p)
    assert e.value.kind == "config" and not rig.p.available()


async def test_a_missing_python_folder_is_unavailable_with_a_reason(rig):
    pi.venv_python(rig.tools).unlink()
    assert rig.p.available() is False and "Python folder" in rig.p.unavailable_reason


async def test_a_worker_that_dies_mid_sentence_gives_an_error_before_it_is_silent(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "die_on_say")
    await rig.p.warmup()
    got = []
    with pytest.raises(TTSError) as e:
        async for c in rig.p.synthesize_stream("Hello.", "", OPTS):
            got.append(c)
    assert e.value.kind == "other" and len(got) == 2               # two frames, then the crash
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    assert len(await collect(rig.p, "Again.")) == 6               # the next sentence gets a fresh worker
    assert rig.spawned == 2 and rig.p.available()


async def test_three_crashes_in_a_row_turn_it_off_until_reset(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "die_on_say")
    for _ in range(3):
        with pytest.raises(TTSError):
            await collect(rig.p)
    assert rig.p.available() is False and "keeps stopping" in rig.p.unavailable_reason
    rig.p.reset()
    assert rig.p.available() is True


async def test_a_good_sentence_between_crashes_resets_the_count(rig, monkeypatch):
    for mode in ("die_on_say", "die_on_say", "ok", "die_on_say", "die_on_say"):
        monkeypatch.setenv("FAKE_POCKET_MODE", mode)
        if mode == "ok":
            await collect(rig.p)
            rig.p.unload()                                         # the next one starts a worker in the new mode
        else:
            with pytest.raises(TTSError):
                await collect(rig.p)
    assert rig.p.available() is True


async def test_an_error_from_the_worker_is_one_sentence_and_the_provider_stays_usable(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "error_on_say")
    with pytest.raises(TTSError) as e:
        await collect(rig.p)
    assert str(e.value) == "Pocket stopped working on a sentence." and e.value.kind == "other"
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    assert rig.p.available() is True


async def test_a_hung_worker_is_killed_and_reported(rig, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "hang_on_say")
    monkeypatch.setattr(tts_pocket, "CHUNK_TIMEOUT_S", 0.4)
    pid = None
    with pytest.raises(TTSError) as e:
        await collect(rig.p)
    pid = rig.starts()[0]["start"]
    assert "stopped responding" in str(e.value) and not rig.p.loaded
    await asyncio.sleep(0.2)
    assert await _gone(pid)


# ------------------------------------------------------------------ the process
async def test_the_worker_is_started_with_one_thread_offline_and_none_of_connors_secrets(rig, monkeypatch):
    monkeypatch.setenv("CONNOR_TEST_SECRET", "s3cret")
    monkeypatch.setenv("SOME_API_KEY", "k3y")
    monkeypatch.setenv("OMP_NUM_THREADS", "8")                     # the child gets one whatever the parent has
    await collect(rig.p)
    env = rig.starts()[0]["env"]
    assert env["OMP_NUM_THREADS"] == "1" and env["MKL_NUM_THREADS"] == "1" and env["HF_HUB_OFFLINE"] == "1"
    assert env["CONNOR_TEST_SECRET"] is None and env["SOME_API_KEY"] is None
    assert Path(env["HF_HOME"]).is_relative_to(rig.tools) and Path(env["TEMP"]).is_relative_to(rig.tools)
    cmd = rig.cmds("load")[0]
    assert Path(cmd["model_dir"]) == pi.model_dir(rig.models)


async def test_the_real_worker_command_is_the_venv_python_isolated_and_utf8(tmp_path, monkeypatch):
    models, tools = make_install(tmp_path, monkeypatch)
    p = PocketTTS(models=models, tools=tools)
    argv = p._argv()
    assert argv[0] == str(pi.venv_python(tools)) and argv[1:3] == ["-I", "-X"] and argv[3] == "utf8"
    assert Path(argv[4]) == pi.WORKER and pi.WORKER.name == "pocket_worker.py"
    assert argv[0] != sys.executable                               # never Connor's own Python


async def test_close_ends_the_worker_for_good(rig):
    await collect(rig.p)
    pid = rig.starts()[0]["start"]
    assert _alive(pid)
    await rig.p.close()
    assert not rig.p.loaded and await _gone(pid)


async def test_reset_unloads_and_the_next_sentence_starts_a_new_worker(rig):
    await collect(rig.p)
    rig.p.reset()
    assert not rig.p.loaded
    await collect(rig.p)
    assert rig.spawned == 2


async def test_idle_unload_ends_the_worker_and_the_next_sentence_starts_another(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    r = Rig(tmp_path, monkeypatch, idle_s=0.3)
    try:
        await collect(r.p)
        pid = r.starts()[0]["start"]
        assert r.p.loaded
        for _ in range(50):
            if not r.p.loaded:
                break
            await asyncio.sleep(0.1)
        assert not r.p.loaded and await _gone(pid)
        await collect(r.p)
        assert r.spawned == 2
    finally:
        await r.p.close()


async def test_speech_in_progress_is_not_unloaded_for_idleness(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_POCKET_MODE", "ok")
    r = Rig(tmp_path, monkeypatch, idle_s=0.2)
    try:
        await collect(r.p, "short [40]")
        r.p._last = time.monotonic() - 10
        got = [c async for c in r.p.synthesize_stream("long [40]", "", OPTS)]
        assert len(got) == 40 and r.spawned == 1
    finally:
        await r.p.close()


async def test_warmup_loads_the_worker_without_speaking(rig):
    await rig.p.warmup()
    assert rig.p.loaded and rig.cmds("say") == [] and rig.spawned == 1
    await rig.p.warmup()
    assert rig.spawned == 1


async def test_warmup_when_not_installed_does_nothing(tmp_path):
    p = PocketTTS(models=tmp_path / "m", tools=tmp_path / "t", command=[sys.executable, FAKE])
    await p.warmup()
    assert not p.loaded


# ------------------------------------------------------------------ voices
async def test_the_built_in_voice_is_the_default_and_loaded_once(rig):
    await collect(rig.p, voice="")
    await collect(rig.p, voice="builtin:alba")
    voices = rig.cmds("voice")
    assert len(voices) == 1 and voices[0]["id"] == "builtin:alba"
    assert Path(voices[0]["path"]) == pi.model_dir(rig.models) / "alba.safetensors"
    says = rig.cmds("say")
    assert [s["voice"] for s in says] == ["builtin:alba", "builtin:alba"]
    assert says[0]["text"] == "Hello there."


async def test_an_imported_voice_is_loaded_from_its_state_file_and_reloaded_when_the_file_changes(rig):
    state = rig.add_pack("storm")
    await collect(rig.p, voice="storm")
    await collect(rig.p, voice="storm")
    loads = [c for c in rig.cmds("voice") if c["id"] == "storm"]
    assert len(loads) == 1 and Path(loads[0]["path"]) == state
    state.write_bytes(b"t" * 12)                                   # the voice was imported again, replaced
    await collect(rig.p, voice="storm")
    assert len([c for c in rig.cmds("voice") if c["id"] == "storm"]) == 2
    assert [s["voice"] for s in rig.cmds("say")] == ["storm"] * 3


async def test_a_restarted_worker_gets_its_voices_again(rig):
    rig.add_pack("storm")
    await collect(rig.p, voice="storm")
    rig.p.unload()
    await collect(rig.p, voice="storm")
    assert len([c for c in rig.cmds("voice") if c["id"] == "storm"]) == 2


@pytest.mark.parametrize("voice, pack_kw, message", [
    ("nope", None, "isn't imported"),
    ("builtin:bob", None, "built-in voice doesn't exist"),
    ("gsv", {"engine": "gptsovits"}, "isn't a Pocket voice"),
    ("broken", {"problem": "A file is damaged."}, "A file is damaged."),
])
async def test_a_voice_that_cannot_speak_is_a_plain_error_before_any_worker_is_used(rig, voice, pack_kw, message):
    if pack_kw is not None:
        rig.add_pack(voice)
        for k, v in pack_kw.items():
            setattr(rig.packs[voice], k, v)
    with pytest.raises(TTSError) as e:
        await collect(rig.p, voice=voice)
    assert message in str(e.value) and e.value.kind == "other" and rig.p.available()
    assert rig.cmds("say") == []


async def test_a_voice_whose_file_vanished_is_a_plain_error(rig):
    state = rig.add_pack("storm")
    state.unlink()
    with pytest.raises(TTSError) as e:
        await collect(rig.p, voice="storm")
    assert "file is missing" in str(e.value)


async def test_the_worker_refusing_a_voice_is_reported_and_the_next_try_asks_again(rig, monkeypatch):
    rig.add_pack("storm")
    monkeypatch.setenv("FAKE_POCKET_MODE", "bad_voice")
    with pytest.raises(TTSError) as e:
        await collect(rig.p, voice="storm")
    assert "couldn't read that voice" in str(e.value)
    assert rig.cmds("say") == []


async def test_list_voices_has_the_built_in_one_and_the_imported_pocket_voices_that_pass(rig, monkeypatch):
    from connor.voice import voicepack
    packs = [SimpleNamespace(id="storm", name="Storm", engine="pocket", problem=""),
             SimpleNamespace(id="old", name="Old", engine="pocket", problem="A file is damaged."),
             SimpleNamespace(id="gsv", name="Gsv", engine="gptsovits", problem="")]
    monkeypatch.setattr(voicepack, "scan", lambda: packs)
    voices = await rig.p.list_voices()
    assert [v["id"] for v in voices] == ["builtin:alba", "storm"]
    assert voices[0]["name"] == "Alba" and all(v["provider"] == "pocket" for v in voices)
    assert {"id", "name", "locale", "gender", "styles", "provider"} <= set(voices[0])


async def test_list_voices_survives_a_failing_voicepack(rig, monkeypatch):
    from connor.voice import voicepack

    def boom():
        raise OSError("disk")
    monkeypatch.setattr(voicepack, "scan", boom)
    assert [v["id"] for v in await rig.p.list_voices()] == ["builtin:alba"]


# ------------------------------------------------------------------ what it never does
def test_it_never_asks_for_a_token_or_a_login():
    """Speaking needs only the ungated files: no Hugging Face account in the install or the provider."""
    for mod in (pi, tts_pocket):
        src = Path(mod.__file__).read_text(encoding="utf-8").lower()
        for banned in ("hf_token", "huggingface_hub", "use_auth_token", "hf auth", "authorization", "bearer"):
            assert banned not in src, (mod.__name__, banned)
    assert pi.WEIGHTS_REPO == "kyutai/pocket-tts-without-voice-cloning"


# ------------------------------------------------------------------ a reply that arrives while Pocket loads
class _Kokoro(TTSProvider):
    name, sample_rate = "kokoro", 24000

    def __init__(self):
        self.calls: list[str] = []

    def available(self):
        return True

    unavailable_reason = ""

    async def synthesize_stream(self, text, voice, opts):
        self.calls.append(text)
        yield b"\x10\x00" * 240

    async def list_voices(self, refresh=False):
        return []


class _Backend:
    samplerate = 24000

    def start(self, fill):
        pass

    def close(self):
        pass


async def _spoken(eng, text):
    r = eng.open_reply("t")
    r.feed(text + " ")
    await r.close()
    end = asyncio.get_running_loop().time() + 3
    while eng._busy or not eng._queue.empty():
        assert asyncio.get_running_loop().time() < end, "never idle"
        await asyncio.sleep(0.005)


async def test_warmup_waits_for_a_load_that_is_already_under_way(tmp_path, monkeypatch):
    """`loaded` is true from the spawn (a few ms), not from the worker's "ready": a warmup that returned on it left
    voices.preview with "Pocket is loading"."""
    monkeypatch.setenv("FAKE_POCKET_MODE", "slow_load")
    monkeypatch.setenv("FAKE_POCKET_LOAD_S", "3")
    rig = Rig(tmp_path, monkeypatch)
    background = asyncio.get_running_loop().create_task(rig.p.warmup())
    try:
        end = time.monotonic() + 10
        while not (rig.p.loaded and rig.p.starting):                    # spawned, not yet ready
            assert time.monotonic() < end, "the load never began"
            await asyncio.sleep(0.005)
        assert rig.p.available() is False
        await asyncio.wait_for(rig.p.warmup(), 15)                      # the one Try (voices.preview) makes
        assert rig.p.available() is True and not rig.p.starting
        await background
        assert rig.spawned == 1
    finally:
        background.cancel()
        await rig.p.close()


async def test_a_reply_that_arrives_while_pocket_loads_is_spoken_by_the_fallback_at_once(tmp_path, monkeypatch):
    from connor.config import Settings
    from connor.voice.player import Player
    from connor.voice.speech import SpeechEngine
    monkeypatch.setenv("FAKE_POCKET_MODE", "slow_load")
    monkeypatch.setenv("FAKE_POCKET_LOAD_S", "4")                       # the worker needs 4 s to answer `load`
    rig = Rig(tmp_path, monkeypatch)
    kokoro, notes = _Kokoro(), []

    async def notify(title, text, level):
        notes.append(title)

    s = Settings()
    s.tts.provider, s.tts.pocket_voice = "pocket", "builtin:alba"
    provs = {"pocket": rig.p, "kokoro": kokoro}
    eng = SpeechEngine(provs, Player(_Backend), lambda: s, notify=notify)
    eng.start()
    try:
        t0 = time.monotonic()
        await _spoken(eng, "The first reply.")
        assert time.monotonic() - t0 < 2.0                              # not after the 4 s load
        assert kokoro.calls == ["The first reply."]                     # Kokoro spoke it
        assert rig.p.starting and not rig.p.loaded and rig.p.available() is False
        assert notes == ["Pocket unavailable - using Kokoro voice"]     # said, once
        t1 = time.monotonic()
        await _spoken(eng, "A second one, still loading.")
        assert time.monotonic() - t1 < 2.0 and kokoro.calls[-1] == "A second one, still loading."
        await asyncio.wait_for(rig.p.warmup(), 10)                      # Try (voices.preview) waits for the load
        assert rig.p.loaded and rig.p.available() is True
        assert rig.spawned == 1                                         # one load, not one per reply
        await _spoken(eng, "Now Pocket speaks.")
        assert kokoro.calls[-1] == "A second one, still loading." and rig.cmds("say")[0]["text"] == "Now Pocket speaks."
    finally:
        await eng.stop()
        await rig.p.close()
