"""The real pocket_worker.py, run as a child process over its pipes, with a stand-in for the pocket_tts package.

The stand-in (written into tmp_path) has the library's surface the worker uses: TTSModel.load_model(config=...),
get_state_for_audio_prompt(path), generate_audio_stream(state, text, stop=event), and utils.config.CONFIGS_DIR with an
english.yaml. What the text says decides what it does: "[N]" frames, "boom" raises, "print" writes to stdout,
"connect" tries the network. No model, no torch, no network.
"""
import json
import os
import queue
import struct
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from connor.voice import pocket_install as pi

WORKER = Path(pi.WORKER)

STUB_INIT = '''
import json, os, socket, sys, threading, time
from pathlib import Path
import numpy as np                     # imported while the worker's stdin thread runs: see test_loading_is_not_stalled

LOG = Path(os.environ["STUB_LOG"])


def note(**kw):
    with open(LOG, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(kw) + "\\n")


class TTSModel:
    sample_rate = 24000
    has_voice_cloning = True

    @classmethod
    def load_model(cls, config=None, **kw):
        import yaml
        cfg = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
        note(loaded=True, weights_path=cfg.get("weights_path"), without="weights_path_without_voice_cloning" in cfg,
             tokenizer=cfg["flow_lm"]["lookup_table"]["tokenizer_path"], replace=cfg.get("replace_characters"),
             env={k: os.environ.get(k) for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "HF_HUB_OFFLINE")})
        return cls()

    def get_state_for_audio_prompt(self, path, truncate=False):
        assert isinstance(path, Path) and path.suffix == ".safetensors", path
        return {"voice": path.name}

    def generate_audio_stream(self, state, text, max_tokens=50, frames_after_eos=None, copy_state=True, stop=None):
        note(say=text, voice=state["voice"], copy_state=copy_state, cloning=self.has_voice_cloning)
        if "boom" in text:
            raise RuntimeError("the model blew up on " + text)
        if "print" in text:
            print("stray noise on stdout")
            sys.stdout.flush()
        if "connect" in text:
            try:
                socket.create_connection(("127.0.0.1", 9), timeout=1)
                note(connected=True)
            except OSError as e:
                note(connect_refused=str(e))
        m = __import__("re").search(r"\\[(\\d+)\\]", text)
        n = int(m.group(1)) if m else 4
        for k in range(n):
            if stop is not None and stop.is_set():
                yield np.full(1920, 0.25, dtype=np.float32)          # like the library: the frame in flight still comes out
                break
            yield np.full(1920, 2.0 if k == 0 else 0.5, dtype=np.float32)      # the first one is out of range: clipped
            time.sleep(0.02)
        note(finished=text)
'''
STUB_CONFIG_PY = '''
from pathlib import Path
CONFIGS_DIR = Path(__file__).resolve().parent.parent / "config"
'''
STUB_YAML = """\
weights_path: hf://kyutai/pocket-tts/languages/english/model.safetensors@db04f0e
weights_path_without_voice_cloning: hf://kyutai/pocket-tts-without-voice-cloning/languages/english/model.safetensors@a7056f5
replace_characters:
  "\\u2019": "'"
flow_lm:
  lookup_table:
    tokenizer_path: hf://kyutai/pocket-tts-without-voice-cloning/languages/english/tokenizer.json@00eac05
"""


@pytest.fixture
def stub(tmp_path):
    pkg = tmp_path / "stub" / "pocket_tts"
    (pkg / "utils").mkdir(parents=True)
    (pkg / "config").mkdir()
    (pkg / "__init__.py").write_text(STUB_INIT, encoding="utf-8")
    (pkg / "utils" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "utils" / "config.py").write_text(STUB_CONFIG_PY, encoding="utf-8")
    (pkg / "config" / "english.yaml").write_text(STUB_YAML, encoding="utf-8")
    launch = tmp_path / "launch.py"
    launch.write_text(textwrap.dedent(f'''
        import runpy, sys
        sys.path.insert(0, {str(tmp_path / "stub")!r})
        runpy.run_path({str(WORKER)!r}, run_name="__main__")
    '''), encoding="utf-8")
    models = tmp_path / "models" / "pocket-tts"
    models.mkdir(parents=True)
    (models / "model.safetensors").write_bytes(b"w")
    (models / "tokenizer.json").write_bytes(b"{}")
    (models / "alba.safetensors").write_bytes(b"a")
    return SimpleStub(tmp_path, launch, models)


class SimpleStub:
    def __init__(self, tmp, launch, models):
        self.tmp, self.launch, self.models = tmp, launch, models
        self.log = tmp / "stub.log"

    def notes(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]


class Client:
    """The protocol, from Connor's side."""

    def __init__(self, stub: SimpleStub):
        self.stub = stub
        env = dict(os.environ, STUB_LOG=str(stub.log), PYTHONUTF8="1")
        for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "HF_HUB_OFFLINE"):
            env.pop(k, None)                                       # the worker must set these itself
        flags = 0x20 if sys.platform == "win32" else 0            # NORMAL priority: the worker lowers its own
        self.proc = subprocess.Popen([sys.executable, "-I", "-X", "utf8", str(stub.launch)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, creationflags=flags)
        self.frames: queue.Queue = queue.Queue()
        self.err: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=lambda: [self.err.append(ln.decode("utf-8", "replace").rstrip())
                                         for ln in iter(self.proc.stderr.readline, b"")], daemon=True).start()

    def _read(self):
        out = self.proc.stdout
        while True:
            head = out.read(5)
            if len(head) < 5:
                break
            n = struct.unpack("<I", head[1:])[0]
            self.frames.put((head[:1], out.read(n) if n else b""))
        self.frames.put((b"E", b""))

    def send(self, **msg):
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        self.proc.stdin.flush()

    def next(self, timeout=30):
        return self.frames.get(timeout=timeout)

    def until(self, types, timeout=30):
        """JSON frames up to the first of `types`, with the audio frames seen on the way: (msg, [pcm...])."""
        audio, end = [], time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                kind, body = self.next(max(0.1, end - time.monotonic()))
            except queue.Empty:
                break
            if kind == b"A":
                audio.append(body)
            elif kind == b"J":
                m = json.loads(body)
                if m.get("type") in types:
                    return m, audio
            elif kind == b"E":
                raise AssertionError("the worker ended: " + " | ".join(self.err[-5:]))
        raise AssertionError(f"no {types} in {timeout}s; stderr: " + " | ".join(self.err[-5:]))

    def load(self):
        self.send(op="load", model_dir=str(self.stub.models))
        return self.until({"ready", "error"})[0]

    def voice(self, vid="v1", name="v.safetensors"):
        p = self.stub.tmp / name
        p.write_bytes(b"s")
        self.send(op="voice", id=vid, path=str(p))
        return self.until({"voice_ok", "error"})[0]

    def say(self, n, voice, text):
        self.send(op="say", n=n, voice=voice, text=text)
        return self.until({"done", "error"})

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for k in self.proc.stdout, self.proc.stderr:
            k.close()


@pytest.fixture
def worker(stub):
    c = Client(stub)
    yield c
    c.close()


@pytest.fixture
def ready(worker):
    assert worker.load()["type"] == "ready"
    worker.voice()
    return worker


# ------------------------------------------------------------------ loading
def test_load_builds_a_local_config_with_the_ungated_files_and_says_ready(worker, stub):
    msg = worker.load()
    assert msg["type"] == "ready" and msg["sample_rate"] == 24000 and msg["version"] == 1
    note = next(n for n in stub.notes() if n.get("loaded"))
    assert Path(note["weights_path"]) == stub.models / "model.safetensors"      # local paths, no hf:// and no network
    assert Path(note["tokenizer"]) == stub.models / "tokenizer.json"
    assert note["without"] is False                                                # the gated/ungated fallback is gone
    assert note["replace"] == {"\u2019": "'"}                                       # the rest of the packaged config kept
    assert (stub.models / "english-local.yaml").is_file()


def test_the_worker_sets_one_thread_and_offline_itself(worker, stub):
    worker.load()
    note = next(n for n in stub.notes() if n.get("loaded"))
    assert note["env"] == {"OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "HF_HUB_OFFLINE": "1"}


def test_a_failed_load_says_so_plainly_and_ends_the_worker(worker, stub):
    (stub.models / "model.safetensors").unlink()
    msg = worker.load()
    assert msg["type"] == "error" and msg["op"] == "load" and msg["message"] == "Pocket couldn't start."
    assert worker.proc.wait(10) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows priority classes")
def test_the_worker_runs_below_normal_priority(worker):
    import psutil
    worker.load()
    me = psutil.Process(worker.proc.pid)
    procs = [me] + me.children(recursive=True)         # a venv's python.exe is a launcher with the real one under it
    assert psutil.Process(worker.proc.pid).nice() == psutil.NORMAL_PRIORITY_CLASS       # started normal
    assert psutil.BELOW_NORMAL_PRIORITY_CLASS in {p.nice() for p in procs[1:] or procs}


def test_loading_is_not_stalled_by_the_thread_that_listens_to_stdin(worker):
    """On Windows a thread parked in a blocking read of the stdin pipe made `import numpy` in the main thread wait
    for good (seen with the real install). The stand-in imports numpy while the worker listens: it has to load."""
    assert worker.load()["type"] == "ready"


# ------------------------------------------------------------------ voices
def test_a_voice_state_is_loaded_by_path_and_a_bad_one_is_refused_plainly(worker, stub):
    worker.load()
    assert worker.voice("a") == {"type": "voice_ok", "id": "a"}
    worker.send(op="voice", id="b", path=str(stub.tmp / "missing.safetensors"))
    m = worker.until({"voice_ok", "error"})[0]
    assert m["type"] == "error" and m["op"] == "voice" and m["message"] == "Pocket couldn't read that voice."
    notapath = stub.tmp / "x.txt"
    notapath.write_bytes(b"x")
    worker.send(op="voice", id="c", path=str(notapath))                             # only safetensors states
    assert worker.until({"voice_ok", "error"})[0]["type"] == "error"
    worker.send(op="voice", id="d", path=str(stub.models / "alba.safetensors"))
    assert worker.until({"voice_ok", "error"})[0] == {"type": "voice_ok", "id": "d"}


def test_the_least_recently_used_voice_is_let_go_after_six(ready, stub):
    for i in range(6):
        ready.voice(f"v{i + 2}", f"v{i + 2}.safetensors")                          # v1 is the first, v2..v7 follow
    msg, _ = ready.say(1, "v1", "Hello.")
    assert msg["type"] == "error" and msg["message"] == "Pocket doesn't have that voice loaded."
    assert ready.say(2, "v7", "Hello.")[0]["type"] == "done"


def test_nothing_works_before_load(worker):
    worker.send(op="say", n=1, voice="x", text="Hi.")
    m = worker.until({"error"})[0]
    assert m["n"] == 1 and m["message"] == "Pocket isn't loaded yet."
    worker.send(op="voice", id="x", path="whatever.safetensors")
    assert worker.until({"error"})[0]["message"] == "Pocket isn't loaded yet."


# ------------------------------------------------------------------ speaking
def test_a_sentence_is_streamed_as_int16_chunks_then_done(ready, stub):
    msg, audio = ready.say(7, "v1", "Hello there. [5]")
    assert msg["type"] == "done" and msg["n"] == 7 and msg["stopped"] is False
    assert msg["samples"] == 5 * 1920 and len(audio) == 5 and msg["first_ms"] >= 0
    first = struct.unpack("<1920h", audio[0])
    later = struct.unpack("<1920h", audio[1])
    assert set(first) == {32767}                                    # 2.0 clipped to full scale
    assert set(later) == {16383}                                    # 0.5 * 32767
    note = next(n for n in stub.notes() if "say" in n)
    assert note["say"] == "Hello there. [5]" and note["voice"] == "v.safetensors" and note["copy_state"] is True
    assert note["cloning"] is False                                 # a voice is never made from audio here


def test_stop_ends_the_sentence_mid_way_and_the_generator_is_run_to_its_end(ready, stub):
    ready.send(op="say", n=1, voice="v1", text="A long one. [200]")
    got = 0
    while got < 2:
        kind, _ = ready.next()
        got += kind == b"A"
    t0 = time.monotonic()
    ready.send(op="stop", n=1)
    msg, more = ready.until({"done", "error"})
    assert msg["type"] == "done" and msg["stopped"] is True and msg["n"] == 1
    assert time.monotonic() - t0 < 1.0                              # within a frame or a few, not the 4 s
    assert got + len(more) < 60 and msg["samples"] < 200 * 1920
    assert any(n.get("finished") for n in stub.notes())            # the library's stream was read to its end
    nxt, audio = ready.say(2, "v1", "After. [3]")
    assert nxt["type"] == "done" and not nxt["stopped"] and len(audio) == 3


def test_a_stop_that_arrives_before_its_sentence_stops_it_before_a_sound(ready):
    ready.send(op="stop", n=5)
    msg, audio = ready.say(5, "v1", "Never heard. [50]")
    assert msg["type"] == "done" and msg["stopped"] is True and audio == [] and msg["samples"] == 0
    msg, audio = ready.say(6, "v1", "Heard. [2]")                    # a stop is for its own sentence only
    assert not msg["stopped"] and len(audio) == 2


def test_a_stop_for_another_sentence_changes_nothing(ready):
    ready.send(op="say", n=1, voice="v1", text="Going on. [30]")
    ready.send(op="stop", n=99)
    msg, audio = ready.until({"done"})
    assert msg["stopped"] is False and len(audio) == 30


def test_a_model_error_is_one_plain_sentence_and_the_worker_goes_on(ready, stub):
    msg, audio = ready.say(1, "v1", "boom")
    assert msg == {"type": "error", "n": 1, "op": "say", "message": "Pocket stopped working on a sentence."}
    assert "blew up" not in json.dumps(msg)                         # the details are for the log, not the user
    assert any("blew up" in ln for ln in ready.err)
    assert ready.say(2, "v1", "Fine. [2]")[0]["type"] == "done"


def test_nothing_to_say_or_too_much_is_refused_with_its_number(ready):
    for n, text in ((1, "   "), (2, "x" * 2001)):
        ready.send(op="say", n=n, voice="v1", text=text)
        m = ready.until({"error"})[0]
        assert m["n"] == n and m["message"] == "Pocket was given nothing it could say."


def test_a_library_that_prints_cannot_corrupt_the_frames(ready):
    msg, audio = ready.say(1, "v1", "print this. [3]")
    assert msg["type"] == "done" and len(audio) == 3 and all(len(a) == 3840 for a in audio)
    time.sleep(0.2)
    assert any("stray noise on stdout" in ln for ln in ready.err)   # it went to stderr, Connor's log


def test_the_network_is_refused_inside_the_worker(ready, stub):
    msg, _ = ready.say(1, "v1", "connect please. [1]")
    assert msg["type"] == "done"
    notes = [n for n in stub.notes() if "connect_refused" in n or n.get("connected")]
    assert notes and "connect_refused" in notes[0] and "never uses the network" in notes[0]["connect_refused"]


# ------------------------------------------------------------------ ending
def test_closing_stdin_ends_the_worker_even_in_the_middle_of_a_sentence(ready):
    ready.send(op="say", n=1, voice="v1", text="A long one. [300]")
    ready.next()
    ready.proc.stdin.close()
    assert ready.proc.wait(10) == 0


def test_quit_ends_it(ready):
    ready.send(op="quit")
    assert ready.proc.wait(10) == 0


def test_a_line_that_is_not_json_is_ignored(ready):
    ready.proc.stdin.write(b"this is not json\n")
    ready.proc.stdin.flush()
    assert ready.say(1, "v1", "Still here. [2]")[0]["type"] == "done"
