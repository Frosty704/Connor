"""Parakeet on the GPU: the server process, the engine contract, the converter, the install, falling back to the
next engine, going idle, the wake gate, open_stt. Fakes only: nothing here loads a model or touches the network.
The real server is in tests/voice/parakeet_gpu_check.py."""
import asyncio
import hashlib
import io
import json
import logging
import pickle
import struct
import subprocess
import sys
import tarfile
import threading
import time
import types
import zipfile
from pathlib import Path

import numpy as np
import pytest

from connor import paths
from connor.config import LOCAL_ENGINES, STT, SettingsStore
from connor.hub import Hub
from connor.voice import local_stt, parakeet_gguf as gg, parakeet_gpu as pg, parakeet_gpu_install as gi
from connor.voice import parakeet_install as pi, stt_parakeet_gpu as gpu
from connor.voice.continuous import UtteranceInfo
from connor.voice.stt_parakeet_gpu import NemoServer, ParakeetGpuEngine, Unavailable, wav_bytes, words_from_reply
from connor.voice.stt_whisper import Transcript, audio_cut_after
from connor.voice.vad import Segment
from connor.voice.wake_gate import WakeGate
from test_parakeet import FakeCore, FakeMic, FakeParakeet, FakeWhisper, PRIVATE

SR = 16000
AUDIO = np.full(SR, 0.1, np.float32)
REPLY = {"text": "Connor, send a message.", "words": [{"word": "Connor,", "start": 0.64, "end": 0.72},
                                                     {"word": "send", "start": 1.28, "end": 1.36},
                                                     {"word": "a", "start": 1.52, "end": 1.52},
                                                     {"word": "message.", "start": 1.6, "end": 1.68}]}


# ------------------------------------------------------------------ small pieces
def test_the_wav_is_float_and_exact():
    data = wav_bytes(np.array([0.5, -0.25], np.float32))
    assert data[:4] == b"RIFF" and data[8:16] == b"WAVEfmt "
    assert struct.unpack("<HHIIHH", data[20:36]) == (3, 1, SR, SR * 4, 4, 32)
    assert data[36:40] == b"data" and struct.unpack("<I", data[40:44])[0] == 8
    assert struct.unpack("<I", data[4:8])[0] == len(data) - 8
    assert np.frombuffer(data[44:], "<f4").tolist() == [0.5, -0.25]


def test_words_join_to_the_text_and_end_a_little_late():
    words = words_from_reply(REPLY["words"])
    assert "".join(w for w, _, _ in words) == REPLY["text"]
    assert words[0] == ("Connor,", 0.64, pytest.approx(0.72 + gpu.WORD_END_PAD_S))


@pytest.mark.parametrize("items", [None, [], [{"word": "a"}], [{"start": 1}], "x"])
def test_no_usable_words(items):
    assert words_from_reply(items) is None


def test_the_cut_falls_after_the_wake_word_and_before_the_request():
    words = words_from_reply(REPLY["words"])
    out = WakeGate("Connor").feed("".join(w for w, _, _ in words), final=True)
    assert out.kind == "final" and out.text == "send a message."
    assert 0.72 * SR < audio_cut_after(words, out.wake_end) < 1.28 * SR


def test_whisper_stays_the_default_and_the_engine_is_local():
    assert STT().engine == "whisper" and "parakeet_gpu" in LOCAL_ENGINES


# ------------------------------------------------------------------ the engine, on a scripted server
class FakeServer:
    made: list = []

    def __init__(self, exe, model):
        self.exe, self.model = exe, model
        self.alive = False
        self.stops = 0
        self.script = list(FakeServer.next_script)
        self.calls = []
        FakeServer.made.append(self)

    next_script: list = []
    start_error: str | None = None

    def start(self, cancelled):
        if FakeServer.start_error:
            raise RuntimeError(FakeServer.start_error)
        self.alive = True

    def stop(self):
        self.alive = False
        self.stops += 1

    def transcribe(self, audio, words):
        self.calls.append((audio, words))
        r = self.script.pop(0) if self.script else REPLY
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def engine(tmp_path):
    FakeServer.made, FakeServer.next_script, FakeServer.start_error = [], [], None
    e = ParakeetGpuEngine(tmp_path / "x.exe", tmp_path / "m.gguf", make_server=FakeServer)
    e.load()
    return e


def test_transcribe_returns_the_shared_transcript(engine):
    r = engine.transcribe(AUDIO, speech_s=0.8)
    assert isinstance(r, Transcript)
    assert (r.text, r.language, r.device, r.dropped, r.audio_s, r.speech_s, r.words) == \
        (REPLY["text"], "en", "cuda", "", 1.0, 0.8, None)


def test_transcribe_with_words(engine):
    r = engine.transcribe(AUDIO, private=True, words=True)
    assert "".join(w for w, _, _ in r.words) == r.text and FakeServer.made[0].calls[0][1] is True


def test_too_short_is_not_decoded(engine):
    assert engine.transcribe(np.zeros(1000, np.float32)).dropped == "short"
    assert engine.transcribe(AUDIO, speech_s=0.1).dropped == "short"
    assert FakeServer.made[0].calls == []


def test_nothing_heard_is_empty(engine):
    FakeServer.made[0].script = [{"text": "", "words": []}]
    r = engine.transcribe(AUDIO, words=True)
    assert (r.text, r.dropped, r.words) == ("", "empty", None)


class Dying(FakeServer):
    """Its process is gone by the time the request comes back."""

    def transcribe(self, audio, words):
        self.alive = False
        raise Unavailable("reset")


def dying_first(tmp_path):
    made = iter([Dying, FakeServer])
    e = ParakeetGpuEngine(tmp_path / "x.exe", tmp_path / "m.gguf", make_server=lambda a, b: next(made)(a, b))
    e.load()
    return e


def test_a_quick_failure_is_tried_again_on_the_same_server(engine):
    first = FakeServer.made[0]
    first.script = [Unavailable("reset")]
    r = engine.transcribe(AUDIO)
    assert r.text == REPLY["text"] and first.stops == 0 and len(FakeServer.made) == 1 and len(first.calls) == 2


def test_a_server_that_dies_is_replaced_and_the_line_kept(engine, tmp_path):
    FakeServer.made = []
    e = dying_first(tmp_path)
    assert e.transcribe(AUDIO).text == REPLY["text"] and len(FakeServer.made) == 2 and e.ready
    assert FakeServer.made[0].stops == 1


def test_a_hung_server_is_replaced_not_waited_for_twice(engine, monkeypatch):
    first = FakeServer.made[0]
    now = [100.0]
    monkeypatch.setattr(gpu.time, "monotonic", lambda: now[0])

    def hang(audio, words):
        now[0] += gpu.REQUEST_TIMEOUT_S
        raise Unavailable("timeout")
    first.transcribe = hang
    assert engine.transcribe(AUDIO).text == REPLY["text"]
    assert first.stops == 1 and len(FakeServer.made) == 2


def test_a_server_that_keeps_failing_raises_and_is_stopped(engine):
    FakeServer.made[0].script = [Unavailable("reset"), Unavailable("reset")]
    with pytest.raises(RuntimeError):
        engine.transcribe(AUDIO)
    assert not engine.ready and all(not s.alive for s in FakeServer.made)


def test_a_restart_that_fails_raises(engine, tmp_path):
    FakeServer.made = []
    e = dying_first(tmp_path)
    FakeServer.start_error = "no GPU memory"
    with pytest.raises(RuntimeError, match="no GPU memory"):
        e.transcribe(AUDIO)
    assert not e.ready


def test_load_replaces_a_process_that_died_on_its_own(engine):
    FakeServer.made[0].alive = False
    assert not engine.ready
    engine.load()
    assert engine.ready and len(FakeServer.made) == 2


def test_decoding_after_unload_fails_clearly(engine):
    engine.unload()
    assert not engine.ready
    with pytest.raises(RuntimeError):
        engine.transcribe(AUDIO)


def test_no_text_in_the_logs(engine, caplog):
    caplog.set_level(logging.DEBUG)
    engine.transcribe(AUDIO, words=True)
    assert "Connor" not in caplog.text and "message" not in caplog.text


def test_idle_time_counts_from_the_last_decode(engine):
    engine._last_used = time.monotonic() - 100
    assert engine.idle_s() >= 99
    engine.transcribe(AUDIO)
    assert engine.idle_s() < 5


# ------------------------------------------------------------------ the process, for real, with a small stand-in
FAKE = Path(__file__).with_name("fake_nemo_server.py")


class Stand(NemoServer):
    mode = "ok"

    def argv(self):
        return [sys.executable, str(FAKE), str(self.port), self.mode]


def test_the_command_line_stays_on_loopback_and_holds_no_secret(tmp_path):
    s = NemoServer(tmp_path / "x.exe", tmp_path / "m.gguf")
    s.port, s.key = 5555, "very-secret-key"
    a = s.argv()
    assert a[a.index("--host") + 1] == "127.0.0.1" and "--no-ui" in a and "very-secret-key" not in " ".join(a)
    assert a[a.index("--device") + 1] == "cuda:0"


def test_a_real_process_loads_answers_and_stops(tmp_path, monkeypatch):
    log = tmp_path / "req.json"
    monkeypatch.setenv("FAKE_NEMO_LOG", str(log))
    s = Stand(Path(sys.executable), tmp_path / "m.gguf")
    s.start(threading.Event())
    try:
        assert s.alive and s.job is not None
        r = s.transcribe(wav_bytes(AUDIO), True)
        assert r["text"] == "hello there" and json.loads(log.read_text()) == {"wav": True, "verbose": True}
        s.transcribe(wav_bytes(AUDIO), False)
        assert json.loads(log.read_text())["verbose"] is False
    finally:
        s.stop()
    assert not s.alive


def test_the_server_refuses_a_wrong_key(tmp_path):
    s = Stand(Path(sys.executable), tmp_path / "m.gguf")
    s.start(threading.Event())
    try:
        s.key = "wrong"
        with pytest.raises(Unavailable):
            s.transcribe(wav_bytes(AUDIO), False)
    finally:
        s.stop()


def test_a_process_that_dies_while_loading_says_so(tmp_path):
    class Die(Stand):
        mode = "die"
    s = Die(Path(sys.executable), tmp_path / "m.gguf")
    with pytest.raises(RuntimeError, match="stopped while it was loading"):
        s.start(threading.Event())
    assert s.proc is None


def test_a_server_that_is_never_ready_is_killed(tmp_path):
    class Slow(Stand):
        mode = "never_ready"
    s = Slow(Path(sys.executable), tmp_path / "m.gguf")
    with pytest.raises(RuntimeError, match="too long"):
        s.start(threading.Event(), timeout=1.0)
    assert s.proc is None


def test_a_load_can_be_cancelled(tmp_path):
    class Slow(Stand):
        mode = "never_ready"
    s = Slow(Path(sys.executable), tmp_path / "m.gguf")
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    with pytest.raises(RuntimeError, match="cancelled"):
        s.start(stop)
    assert s.proc is None


def test_an_error_from_the_server_is_unavailable(tmp_path):
    class Bad(Stand):
        mode = "error"
    s = Bad(Path(sys.executable), tmp_path / "m.gguf")
    s.start(threading.Event())
    try:
        with pytest.raises(Unavailable):
            s.transcribe(wav_bytes(AUDIO), False)
    finally:
        s.stop()


def test_it_ends_with_its_parent(tmp_path):
    """Killed outright, as a crash would: the job object takes the child along."""
    code = (f"import sys,threading,time\nsys.path[:0]={[str(paths.CORE), str(Path(__file__).parent)]!r}\n"
            "from test_parakeet_gpu import Stand\nfrom pathlib import Path\n"
            "s=Stand(Path(sys.executable),Path('m'))\ns.start(threading.Event())\nprint(s.proc.pid,flush=True)\ntime.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        import psutil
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


# ------------------------------------------------------------------ the converter
def test_names_and_types():
    assert gg.remap("decoder.prediction.dec_rnn.lstm.weight_ih_l1") == "decoder.prediction.dec_rnn.lstm.ih_l1.weight"
    assert gg.remap("preprocessor.featurizer.fb") is None
    assert gg.remap("encoder.layers.0.conv.batch_norm.num_batches_tracked") is None
    assert gg.type_of("joint.enc.weight") == gg.Q8_0 and gg.type_of("joint.enc.bias") == gg.F32
    assert gg.type_of("encoder.layers.3.conv.depthwise_conv.weight") == gg.F16
    assert gg.type_of("decoder.prediction.embed.weight") == gg.F16
    assert gg.type_of("encoder.layers.3.conv.pointwise_conv1.weight") == gg.Q8_0


def test_q8_is_ggml_block_format():
    x = np.zeros(32, np.float32)
    x[0], x[1], x[2] = 1.0, -0.5, 1 / 254          # the last is exactly half a step: roundf goes away from zero
    out = gg.quantize_q8(x)
    assert len(out) == 34
    assert np.frombuffer(out[:2], np.float16)[0] == np.float16(1 / 127)
    q = np.frombuffer(out[2:], np.int8)
    assert q[0] == 127 and q[1] == -64 and q[2] == 1 and q[3] == 0


def test_an_empty_block_stays_empty():
    assert gg.quantize_q8(np.zeros(32, np.float32)) == bytes(34)


def test_tables_have_the_runtimes_shape():
    assert gg.positions().shape == (9999, 1024) and gg.mel_filters().shape == (128, 257)
    assert gg.positions()[4999, 0] == 0.0                # position zero
    assert gg.mel_filters().max() > 0 and (gg.mel_filters() >= 0).all()


def test_tokens_come_out_of_the_proto_by_hand():
    def piece(text):
        b = text.encode()
        inner = bytes([0x0a, len(b)]) + b + b"\x15\x00\x00\x80\xbf"
        return bytes([0x0a, len(inner)]) + inner
    assert gg.spm_pieces(piece("<unk>") + piece("▁the") + b"\x12\x02\x08\x01") == ["<unk>", "▁the"]


def test_the_checkpoint_reader_builds_nothing_but_tensors():
    evil = pickle.dumps(types.SimpleNamespace, protocol=2)
    with pytest.raises(gg.ConvertError):
        gg._Pickle(io.BytesIO(evil)).load()
    import os
    with pytest.raises(gg.ConvertError):
        gg._Pickle(io.BytesIO(pickle.dumps(os.system, protocol=2))).load()


def small_nemo(path, monkeypatch):
    """A checkpoint with the real layout: a tar, a zip in it, and a pickle that names torch without torch."""
    torch, utils = types.ModuleType("torch"), types.ModuleType("torch._utils")

    class FloatStorage:
        pass

    class LongStorage:
        pass

    def _rebuild_tensor_v2(*a):
        raise AssertionError

    FloatStorage.__module__ = LongStorage.__module__ = "torch"
    FloatStorage.__qualname__, LongStorage.__qualname__ = "FloatStorage", "LongStorage"
    _rebuild_tensor_v2.__module__, _rebuild_tensor_v2.__qualname__ = "torch._utils", "_rebuild_tensor_v2"
    torch.FloatStorage, torch.LongStorage, utils._rebuild_tensor_v2 = FloatStorage, LongStorage, _rebuild_tensor_v2
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "torch._utils", utils)

    class T:
        def __init__(self, key, shape, kind=FloatStorage):
            self.key, self.shape, self.kind = key, shape, kind

        def __reduce__(self):
            stride, step = [], 1
            for n in reversed(self.shape):
                stride.insert(0, step)
                step *= n
            return _rebuild_tensor_v2, (("storage", self.kind, self.key), 0, self.shape, tuple(stride), False, None)

    class P(pickle.Pickler):
        def persistent_id(self, o):
            return ("storage", o[1], o[2], "cpu", 1) if isinstance(o, tuple) and o and o[0] == "storage" else None

    tensors = {"joint.enc.weight": (T("0", (2, 32)), np.arange(64, dtype="<f4")),
               "joint.enc.bias": (T("1", (2,)), np.array([1.0, 2.0], "<f4")),
               "encoder.layers.0.conv.pointwise_conv1.weight": (T("2", (1, 32, 1)), np.ones(32, "<f4")),
               "decoder.prediction.embed.weight": (T("3", (2, 2)), np.array([1, 2, 3, 4], "<f4")),
               "decoder.prediction.dec_rnn.lstm.bias_hh_l0": (T("4", (1,)), np.array([9.0], "<f4")),
               "preprocessor.featurizer.fb": (T("5", (1,)), np.array([0.0], "<f4")),
               "encoder.layers.0.conv.batch_norm.num_batches_tracked": (T("6", (1,), LongStorage), np.array([1], "<i8"))}
    buf = io.BytesIO()
    P(buf, protocol=2).dump({k: v[0] for k, v in tensors.items()})
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("model_weights/data.pkl", buf.getvalue())
        for t, data in tensors.values():
            zf.writestr(f"model_weights/data/{t.key}", data.tobytes())

    def piece(text):
        b = text.encode()
        inner = bytes([0x0a, len(b)]) + b
        return bytes([0x0a, len(inner)]) + inner
    proto = piece("a") + piece("b")
    with tarfile.open(path, "w") as tar:
        for name, data in (("./abc_tokenizer.model", proto), ("./model_weights.ckpt", z.getvalue())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return proto


def read_gguf(path):
    """Enough of a reader to check the layout, on its own terms."""
    b = Path(path).read_bytes()
    assert b[:4] == b"GGUF"
    version, n_tensors, n_kv = struct.unpack_from("<IQQ", b, 4)
    i = 24

    def text():
        nonlocal i
        n = struct.unpack_from("<Q", b, i)[0]
        i += 8 + n
        return b[i - n:i].decode()

    kv = {}
    sizes = {7: 1, 4: 4, 5: 4, 6: 4}
    for _ in range(n_kv):
        k = text()
        kind = struct.unpack_from("<I", b, i)[0]
        i += 4
        if kind == 8:
            kv[k] = text()
        elif kind == 9:
            sub, n = struct.unpack_from("<IQ", b, i)
            i += 12
            kv[k] = [text() for _ in range(n)]
        else:
            kv[k] = struct.unpack_from({7: "<?", 4: "<I", 5: "<i", 6: "<f"}[kind], b, i)[0]
            i += sizes[kind]
    tensors = {}
    for _ in range(n_tensors):
        name = text()
        dims = struct.unpack_from("<I", b, i)[0]
        i += 4
        shape = struct.unpack_from(f"<{dims}Q", b, i)
        i += 8 * dims
        kind, off = struct.unpack_from("<IQ", b, i)
        i += 12
        tensors[name] = (kind, shape, off)
    data = (i + 31) // 32 * 32
    return version, kv, tensors, data, b


def test_a_small_checkpoint_converts(tmp_path, monkeypatch):
    nemo = tmp_path / "m.nemo"
    proto = small_nemo(nemo, monkeypatch)
    seen = []
    gg.convert(nemo, tmp_path / "out.gguf", seen.append)
    version, kv, tensors, data, b = read_gguf(tmp_path / "out.gguf")
    assert version == 3 and seen and kv["general.file_type"] == 7 and kv["asr.encoder.offline_left_ctx"] == -1
    assert kv["asr.tokenizer.vocab"] == ["a", "b"] and kv["asr.head_type"] == "rnnt"
    import base64
    assert base64.b64decode(kv["asr.tokenizer.spm_model"]) == proto
    assert list(tensors)[:2] == ["encoder.pos_enc.pe", "preprocessor.fb"]
    assert tensors["encoder.pos_enc.pe"][:2] == (gg.F32, (1024, 9999))
    assert tensors["joint.enc.weight"][:2] == (gg.Q8_0, (32, 2))
    assert tensors["encoder.layers.0.conv.pointwise_conv1.weight"][:2] == (gg.Q8_0, (32, 1))       # squeezed
    assert tensors["decoder.prediction.embed.weight"][:2] == (gg.F16, (2, 2))
    assert "decoder.prediction.dec_rnn.lstm.hh_l0.bias" in tensors
    assert "preprocessor.featurizer.fb" not in tensors
    assert not any("num_batches" in n for n in tensors)
    assert all(off % 32 == 0 for _, _, off in tensors.values())
    off = tensors["joint.enc.bias"][2]
    assert np.frombuffer(b, "<f4", 2, data + off).tolist() == [1.0, 2.0]
    off = tensors["decoder.prediction.embed.weight"][2]
    assert np.frombuffer(b, "<f2", 4, data + off).tolist() == [1.0, 2.0, 3.0, 4.0]


def test_a_broken_checkpoint_is_a_clear_error(tmp_path):
    bad = tmp_path / "bad.nemo"
    bad.write_bytes(b"not a tar")
    with pytest.raises(gg.ConvertError):
        gg.convert(bad, tmp_path / "out.gguf")


# ------------------------------------------------------------------ the install
BIN = {"nemo-speech.exe": b"exe", "ggml.dll": b"dll"}


def small_runtime(monkeypatch, tmp_path):
    archive = tmp_path / "runtime.zip"
    prefix = f"{gi._ZIP}/bin/"
    with zipfile.ZipFile(archive, "w") as z:
        for n, b in BIN.items():
            z.writestr(prefix + n, b)
        z.writestr(f"{gi._ZIP}/lib/other.lib", b"no")
        z.writestr(f"{prefix}sub/deep.dll", b"no")
        z.writestr("../escape.txt", b"no")
    raw = archive.read_bytes()
    folder = tmp_path / "expected"
    folder.mkdir()
    for n, b in BIN.items():
        (folder / n).write_bytes(b)
    monkeypatch.setattr(gi, "RUNTIME_SIZE", len(raw))
    monkeypatch.setattr(gi, "RUNTIME_SHA256", hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(gi, "RUNTIME_DIGEST", gi.runtime_digest(folder))
    return raw


def small_setup(monkeypatch, tmp_path):
    """Pinned numbers for tiny files, a fake network and a fake conversion."""
    raw = small_runtime(monkeypatch, tmp_path)
    nemo = b"the checkpoint"
    model = b"H" * 8 + b"table" + b"weights"
    monkeypatch.setattr(gi, "NEMO_SIZE", len(nemo))
    monkeypatch.setattr(gi, "NEMO_SHA256", hashlib.sha256(nemo).hexdigest())
    monkeypatch.setattr(gi, "MODEL_SIZE", len(model))
    monkeypatch.setattr(gi, "TABLE_START", 8)
    monkeypatch.setattr(gi, "TABLE_END", 13)
    monkeypatch.setattr(gi, "MODEL_BODY_SHA256", hashlib.sha256(b"H" * 8 + b"weights").hexdigest())
    fetched = []

    def fake_download(url, dest, size, digest, progress, what):
        fetched.append(url)
        body = raw if url == gi.RUNTIME_URL else nemo
        if hashlib.sha256(body).hexdigest() != digest:
            raise gi.InstallError("checksum")
        dest.write_bytes(body)
    monkeypatch.setattr(gi, "download", fake_download)
    made = {"model": model}

    def fake_convert(src, out, progress=None):
        assert Path(src).read_bytes() == nemo
        Path(out).write_bytes(made["model"])
    monkeypatch.setattr(gi.parakeet_gguf, "convert", fake_convert)
    return fetched, made, nemo


def where(tmp_path):
    return dict(models=tmp_path / "models", tools=tmp_path / "tools")


def test_install_brings_the_server_and_builds_the_model(monkeypatch, tmp_path):
    fetched, _, _ = small_setup(monkeypatch, tmp_path)
    stages = []
    r = gi.install(progress=lambda d: stages.append(d["stage"]), **where(tmp_path))
    assert r["ok"] and not r["skipped"] and gi.installed(tmp_path / "models", tmp_path / "tools")
    assert fetched == [gi.RUNTIME_URL, gi.NEMO_URL] and stages[-1] == "done"
    assert sorted(p.name for p in gi.runtime_dir(tmp_path / "tools").iterdir()) == sorted(BIN)
    assert not list((tmp_path / "tools" / "_downloads").iterdir())        # the big .nemo is gone
    assert not list(tmp_path.rglob("escape*")) and not list(tmp_path.rglob("deep.dll"))
    assert gi.install(**where(tmp_path))["skipped"] and len(fetched) == 2


def test_only_pinned_https_downloads():
    assert gi.RUNTIME_URL.startswith("https://github.com/NVIDIA/") and "/v0.3.0/" in gi.RUNTIME_URL
    assert gi.NEMO_URL.startswith("https://huggingface.co/nvidia/") and "/resolve/fe53cd88" in gi.NEMO_URL


def test_a_wrong_conversion_is_refused_and_leaves_nothing(monkeypatch, tmp_path):
    _, made, _ = small_setup(monkeypatch, tmp_path)
    made["model"] = b"H" * 8 + b"table" + b"WEIGHTS"
    with pytest.raises(gi.InstallError, match="checksum"):
        gi.install(**where(tmp_path))
    assert not gi.installed(tmp_path / "models", tmp_path / "tools")
    assert not list((tmp_path / "models").rglob("*.gguf*"))


def test_the_position_table_may_differ(monkeypatch, tmp_path):
    _, made, _ = small_setup(monkeypatch, tmp_path)
    made["model"] = b"H" * 8 + b"TABLE" + b"weights"
    assert gi.install(**where(tmp_path))["ok"]


def test_a_wrong_server_is_refused_and_keeps_the_good_one_out(monkeypatch, tmp_path):
    small_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gi, "RUNTIME_DIGEST", "0" * 64)
    with pytest.raises(gi.InstallError, match="checksum"):
        gi.install(**where(tmp_path))
    assert not gi.exe_path(tmp_path / "tools").exists()
    assert not (tmp_path / "tools" / "nemo-speech.partial").exists()


def test_install_from_a_folder_with_the_nemo(monkeypatch, tmp_path):
    fetched, _, nemo = small_setup(monkeypatch, tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / gi.NEMO_NAME).write_bytes(nemo)
    gi.install(source=src, **where(tmp_path))
    assert gi.installed(tmp_path / "models", tmp_path / "tools") and fetched == [gi.RUNTIME_URL]
    assert (src / gi.NEMO_NAME).exists()                                  # someone else's file stays


def test_install_from_a_folder_checks_what_it_takes(monkeypatch, tmp_path):
    small_setup(monkeypatch, tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / gi.NEMO_NAME).write_bytes(b"something else!")
    with pytest.raises(gi.InstallError, match="checksum"):
        gi.install(source=src, **where(tmp_path))
    (src / gi.NEMO_NAME).unlink()
    with pytest.raises(gi.InstallError, match="isn't in that folder"):
        gi.install(source=src, **where(tmp_path))


def test_install_from_a_folder_with_a_finished_model(monkeypatch, tmp_path):
    _, made, _ = small_setup(monkeypatch, tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / gi.MODEL_NAME).write_bytes(made["model"])
    assert gi.install(source=src, **where(tmp_path))["ok"]


def test_no_room_no_write(monkeypatch, tmp_path):
    small_setup(monkeypatch, tmp_path)
    from connor.translate import install as tr
    monkeypatch.setattr(tr.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=1000))
    with pytest.raises(gi.InstallError, match="disk space"):
        gi.install(**where(tmp_path))


def test_installed_needs_the_marker_the_server_and_the_size(monkeypatch, tmp_path):
    small_setup(monkeypatch, tmp_path)
    gi.install(**where(tmp_path))
    a = (tmp_path / "models", tmp_path / "tools")
    assert gi.installed(*a)
    gi.exe_path(a[1]).unlink()
    assert not gi.installed(*a)
    gi.install(force=True, **where(tmp_path))
    gi.model_path(a[0]).write_bytes(b"x")
    assert not gi.installed(*a)
    gi.install(force=True, **where(tmp_path))
    (gi.model_dir(a[0]) / ".installed").unlink()
    assert not gi.installed(*a)


def test_the_cpu_engine_is_a_separate_install(monkeypatch, tmp_path):
    small_setup(monkeypatch, tmp_path)
    gi.install(**where(tmp_path))
    assert not pi.installed(tmp_path / "models")


# ------------------------------------------------------------------ the service
class FakeGpu:
    """ParakeetGpuEngine's surface, scripted."""

    def __init__(self):
        self.ready = False
        self.loads = self.unloads = 0
        self.script, self.calls = [], []
        self.fail = self.load_fail = None
        self.idle = 0.0

    def idle_s(self):
        return self.idle

    def load(self):
        self.loads += 1
        if self.load_fail:
            raise RuntimeError(self.load_fail)
        self.ready = True

    def unload(self):
        self.unloads += 1
        self.ready = False

    def transcribe(self, audio, *, private=False, words=False, speech_s=None):
        self.calls.append({"private": private, "words": words, "speech_s": speech_s})
        if self.fail:
            raise RuntimeError(self.fail)
        text, wl = self.script.pop(0) if self.script else ("", None)
        return Transcript(text, 5, 1.0, 1.0, "en", "cuda", "" if text else "empty", words=wl if words else None)


@pytest.fixture
async def make(monkeypatch, tmp_path, caplog):
    from connor import secrets
    from connor.voice import azure_common, service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(azure_common, "have_creds", lambda: False)
    caplog.set_level(logging.DEBUG)
    made = []

    async def build(installed=True, cpu_installed=False, **stt):
        env = types.SimpleNamespace(installed=installed, cpu=cpu_installed)
        monkeypatch.setattr(gi, "installed", lambda models=None, tools=None: env.installed)
        monkeypatch.setattr(pi, "installed", lambda models=None: env.cpu)
        h = Hub()
        h.bind_loop(asyncio.get_running_loop())
        events: list = []
        h.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d, default=str)))))
        st = SettingsStore(tmp_path / "settings.json")
        st.update({"general": {"sound_effects": False}, "stt": {"engine": "parakeet_gpu", **stt}})
        svc = vs.create(FakeCore(h, st))
        svc.core.services["voice"] = svc
        svc.hotkeys.start = lambda b: None
        svc.mic_factory = FakeMic
        fg, fp, fw = FakeGpu(), FakeParakeet(), FakeWhisper()
        svc.pgpu.make = lambda: fg
        monkeypatch.setattr(vs, "ParakeetEngine", lambda threads: fp)
        loads: list = []

        def load_whisper():
            loads.append(1)
            svc.whisper = fw
        svc._start_whisper_load = load_whisper
        agent: list = []

        async def on_utt(text, meta):
            agent.append((text, meta))
        svc.on_utterance(on_utt)
        env.__dict__.update(svc=svc, hub=h, st=st, events=events, gpu=fg, cpu_engine=fp, whisper=fw, whisper_loads=loads,
                            agent=agent, caplog=caplog)
        await svc.start()
        made.append(svc)
        await loaded(env)
        return env

    yield build
    for svc in made:
        await svc.stop()


async def settle(n=30):
    for _ in range(n):
        await asyncio.sleep(0)


async def loaded(env):
    """Loads run on a worker thread, so counting loop turns isn't enough."""
    for task in (env.svc.pgpu.task, env.svc._parakeet_task):
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), 5)
    await settle()


def notices(env):
    return [d.get("title", "") for t, d in env.events if t == "notify"]


async def test_selected_and_installed_it_loads_instead_of_whisper(make):
    env = await make()
    assert env.svc._effective_engine() == "parakeet_gpu"
    assert env.gpu.loads == 1 and env.whisper_loads == [] and env.svc.whisper is None and env.cpu_engine.loads == 0
    assert env.hub.state["stt_ready"] is True and notices(env) == []


async def test_not_installed_uses_parakeet_cpu_when_it_can(make):
    env = await make(installed=False, cpu_installed=True)
    assert env.svc._effective_engine() == "parakeet" and env.cpu_engine.loads == 1 and env.gpu.loads == 0
    await env.svc._engine_fallback_notice()
    assert notices(env) == ["Parakeet GPU not installed - using Parakeet CPU"]


async def test_nothing_local_installed_is_whisper(make):
    env = await make(installed=False)
    await env.svc._engine_fallback_notice()
    assert env.svc._effective_engine() == "whisper" and env.whisper_loads
    assert notices(env) == ["Parakeet GPU not installed - using Whisper"]


@pytest.mark.parametrize("language", ["ja", ""])
async def test_another_language_is_whisper_with_a_notice(make, language):
    env = await make(cpu_installed=True, language=language)
    await env.svc._engine_fallback_notice()
    assert env.svc._effective_engine() == "whisper" and env.gpu.loads == 0 and env.cpu_engine.loads == 0
    assert notices(env) == ["Parakeet GPU hears English only - using Whisper"]


async def test_it_decodes_and_post_correction_stays(make):
    env = await make(custom_words=["Quillfeather"])
    env.gpu.script = [("message quill feather please", None)]
    text, used = await env.svc._transcribe("parakeet_gpu", AUDIO, speech_s=0.7)
    assert (text, used) == ("message Quillfeather please", "parakeet_gpu")
    assert env.gpu.calls[-1]["speech_s"] == 0.7 and env.whisper.calls == 0


async def test_a_failure_hands_this_utterance_to_parakeet_cpu(make):
    env = await make(cpu_installed=True)
    env.gpu.fail = "server gone"
    env.cpu_engine.script = [("from the cpu", None)]
    text, used = await env.svc._transcribe("parakeet_gpu", AUDIO)
    await settle()
    assert (text, used) == ("from the cpu", "parakeet")
    assert notices(env) == ["Parakeet GPU failed - using Parakeet CPU"]
    assert env.gpu.unloads == 1 and env.svc._effective_engine() == "parakeet"


async def test_a_failure_with_no_cpu_engine_hands_it_to_whisper(make):
    env = await make()
    env.gpu.fail = "server gone"
    env.svc.whisper = env.whisper
    env.whisper.text = "from whisper"
    assert await env.svc._transcribe("parakeet_gpu", AUDIO) == ("from whisper", "whisper")
    await settle()
    assert notices(env) == ["Parakeet GPU failed - using Whisper"]


async def test_a_failed_load_moves_on_too(make):
    env = await make(installed=True, cpu_installed=True, engine="whisper")
    env.gpu.load_fail = "no GPU memory"
    env.st.update({"stt": {"engine": "parakeet_gpu"}})
    await env.svc._apply_settings({"stt"})
    await loaded(env)
    await settle()
    assert env.svc._effective_engine() == "parakeet" and env.svc.pgpu.error == "no GPU memory"
    async with asyncio.timeout(10):
        while env.cpu_engine.loads == 0:         # the load runs on a worker thread
            await asyncio.sleep(0.01)
    assert notices(env) == ["Parakeet GPU failed - using Parakeet CPU"] and env.cpu_engine.loads == 1


async def test_the_notice_comes_once(make):
    env = await make(cpu_installed=True)
    env.gpu.fail = "gone"
    env.cpu_engine.script = [("a", None), ("b", None)]
    await env.svc._transcribe("parakeet_gpu", AUDIO)
    await env.svc._transcribe(env.svc._effective_engine(), AUDIO)
    assert len(notices(env)) == 1


async def test_changing_the_engine_tries_again_and_says_so_again(make):
    env = await make(cpu_installed=True)
    await env.svc.pgpu.failed("gone")
    env.st.update({"stt": {"engine": "whisper"}})
    await env.svc._apply_settings({"stt"})
    assert env.svc.pgpu.ready() == (True, "") and not env.svc._notified & set(pg.NOTICES)


async def test_it_comes_back_by_itself(make, monkeypatch):
    env = await make(cpu_installed=True)
    await env.svc.pgpu.failed("gone")
    await loaded(env)
    assert env.svc._effective_engine() == "parakeet"
    await env.svc.pgpu.tick()
    assert env.gpu.loads == 1                                  # not yet
    env.svc.pgpu.retry_at = 0
    await env.svc.pgpu.tick()
    await loaded(env)
    assert env.gpu.loads == 2 and env.svc._effective_engine() == "parakeet_gpu" and not env.svc.pgpu.error
    assert "Parakeet GPU is back" in notices(env)
    assert env.cpu_engine.unloads == 1 and env.svc.parakeet is None


async def test_a_retry_that_fails_stays_quiet_and_waits(make):
    env = await make(cpu_installed=True)
    await env.svc.pgpu.failed("gone")
    await loaded(env)
    env.gpu.load_fail = "still no room"
    env.svc.pgpu.retry_at = 0
    await env.svc.pgpu.tick()
    assert env.svc._effective_engine() == "parakeet" and env.svc.pgpu.retry_at > time.monotonic() + 100
    assert notices(env) == ["Parakeet GPU failed - using Parakeet CPU"]


async def test_selecting_another_engine_frees_the_gpu(make):
    env = await make()
    assert env.gpu.ready
    env.st.update({"stt": {"engine": "whisper"}})
    await env.svc._apply_settings({"stt"})
    await settle()
    assert env.gpu.unloads == 1 and not env.gpu.ready and env.svc.pgpu.engine is None


async def test_selecting_it_frees_whisper(make):
    env = await make(engine="whisper")
    await settle()
    env.st.update({"stt": {"engine": "parakeet_gpu"}})
    await env.svc._apply_settings({"stt"})
    await loaded(env)
    assert env.whisper.unloads == 1 and env.svc.whisper is None and env.gpu.loads == 1


async def test_a_feature_keeps_it_while_another_engine_is_selected(make):
    env = await make()
    await env.svc.ensure_parakeet_gpu("feature")
    env.st.update({"stt": {"engine": "whisper"}})
    await env.svc._apply_settings({"stt"})
    await loaded(env)
    assert env.gpu.unloads == 0 and env.svc.pgpu.loaded
    await env.svc.release_parakeet_gpu("feature")
    assert env.gpu.unloads == 1 and not env.svc.pgpu.loaded


async def test_idle_gives_the_memory_back_and_the_next_request_brings_it_back(make):
    env = await make()
    env.gpu.idle = pg.IDLE_UNLOAD_S - 1
    await env.svc.pgpu.tick()
    assert env.gpu.ready
    env.gpu.idle = pg.IDLE_UNLOAD_S + 1
    await env.svc.pgpu.tick()
    assert not env.gpu.ready and env.svc.pgpu.asleep and env.svc.pgpu.status()["asleep"]
    await env.svc._update_ready()
    assert env.hub.state["stt_ready"] is True and env.svc._effective_engine() == "parakeet_gpu"
    env.gpu.script = [("hello", None)]
    assert await env.svc._transcribe("parakeet_gpu", AUDIO) == ("hello", "parakeet_gpu")
    assert env.gpu.loads == 2 and not env.svc.pgpu.asleep and notices(env) == []


async def test_a_feature_keeps_it_awake(make):
    env = await make()
    await env.svc.ensure_parakeet_gpu("feature")
    env.gpu.idle = pg.IDLE_UNLOAD_S + 1
    await env.svc.pgpu.tick()
    assert env.gpu.ready


async def test_the_talk_key_wakes_it(make, monkeypatch):
    from connor.voice import service as vs
    env = await make()
    env.gpu.idle = pg.IDLE_UNLOAD_S + 1
    await env.svc.pgpu.tick()
    monkeypatch.setattr(vs, "MicCapture", lambda *a, **k: types.SimpleNamespace(start=lambda: None, stop=lambda: None))
    env.svc._want_listen = True
    await env.svc._ptt_start_async()
    await loaded(env)
    assert env.gpu.ready


async def test_stopping_connor_stops_the_server(make):
    env = await make()
    await env.svc.stop()
    assert not env.gpu.ready and env.gpu.unloads == 1


async def test_status_and_commands(make):
    env = await make(cpu_installed=True)
    st = env.hub.handlers["parakeet_gpu.status"]({}, None)
    assert st["engine"] == "parakeet_gpu" and st["selected"] and st["active"] and st["loaded"] and st["english"]
    assert st["disk_mb"] == gi.DISK_MB and st["gpu_mb"] == gi.GPU_MB and st["system_gb"] == gi.SYSTEM_GB
    assert st["fallback"] == "Parakeet CPU" and "parakeet_gpu.install" in env.hub.handlers


async def test_one_install_at_a_time_and_it_takes_over(make, monkeypatch):
    env = await make(installed=False)
    release = threading.Event()

    def fake_install(progress=None):
        release.wait(5)
        env.installed = True
        return {"ok": True}
    monkeypatch.setattr(gi, "install", fake_install)
    assert (await env.svc.pgpu.install())["started"] is True
    assert (await env.svc.pgpu.install())["started"] is False
    release.set()
    await asyncio.wait_for(asyncio.shield(env.svc.pgpu.install_task), 5)
    await loaded(env)
    assert env.svc._effective_engine() == "parakeet_gpu" and env.gpu.ready


# ------------------------------------------------------------------ the wake path
async def wake_env(make, **stt):
    env = await make(**stt)
    env.st.update({"hotkeys": {"talk_mode": "wake"}})
    await env.svc.wake.start(open_mic=False)
    await settle()
    return env


def segment(audio=AUDIO):
    return UtteranceInfo(Segment(audio, 0.0, len(audio) / SR, 900.0, closed_s=len(audio) / SR), overlapped=False,
                         barged=False, speech_after_ms=0.0, check_echo=False)


async def test_wake_is_private_and_gated(make):
    env = await wake_env(make)
    env.gpu.script = [(f"the {PRIVATE} is ready", None), (f"the {PRIVATE} is ready Connor, what time is it", None)]
    for _ in range(2):
        await env.svc.wake._on_segment(segment(), None, False, 0.0)
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"] and env.agent[0][1]["engine"] == "parakeet_gpu"
    assert all(c["private"] is True and c["speech_s"] == 0.9 for c in env.gpu.calls)
    assert PRIVATE not in json.dumps(env.events) and PRIVATE not in env.caplog.text
    await env.svc.wake.stop()


async def test_wake_is_allowed(make):
    env = await wake_env(make)
    assert env.svc.wake.check_allowed() == "" and env.svc.wake.listener is not None
    await env.svc.wake.stop()


async def test_the_azure_hybrid_gets_only_audio_after_the_wake_word(make, monkeypatch):
    from connor.voice import azure_common, stt_azure
    from test_parakeet import FakeAzure
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    monkeypatch.setattr(stt_azure, "AzureSTTSession", FakeAzure)
    FakeAzure.made = []
    env = await wake_env(make, wake_prompt_engine="azure")
    audio = np.arange(3 * SR, dtype=np.float32) / (3 * SR)
    text = f"{PRIVATE} Connor, what time is it"
    items = [{"word": w, "start": s, "end": s + 0.08} for w, s in
             zip(text.split(), (0.2, 0.9, 1.5, 1.7, 1.9, 2.1))]
    env.gpu.script = [(text, words_from_reply(items))]
    await env.svc.wake._on_segment(segment(audio), None, False, 0.0)
    await settle()
    assert env.gpu.calls[0]["words"] is True
    sent = [s for s in FakeAzure.made if s.pushed]
    assert len(sent) == 1
    first = sent[0].pushed[0][0] * (3 * SR)
    assert (0.98 + gpu.WORD_END_PAD_S) * SR <= first <= 1.5 * SR
    assert env.agent[0][0] == "the request from azure"
    await env.svc.wake.stop()


async def test_wake_falls_to_the_cpu_engine_and_stays_private(make):
    env = await wake_env(make, cpu_installed=True)
    env.gpu.fail = "gone"
    env.cpu_engine.script = [("Connor, what time is it", None)]
    await env.svc.wake._on_segment(segment(), None, False, 0.0)
    await settle()
    assert env.agent[0][0] == "what time is it" and env.agent[0][1]["engine"] == "parakeet"
    assert env.cpu_engine.calls[-1]["private"] is True
    await env.svc.wake.stop()


async def test_wake_falls_to_whisper(make):
    env = await wake_env(make)
    env.gpu.fail = "gone"
    env.svc._start_whisper_load()
    env.whisper.text = "Connor, what time is it"
    await env.svc.wake._on_segment(segment(), None, False, 0.0)
    await settle()
    assert env.agent[0][0] == "what time is it" and env.agent[0][1]["engine"] == "whisper"
    await env.svc.wake.stop()


# ------------------------------------------------------------------ open_stt, for features
def open_for(env, **kw):
    return local_stt.open_stt(env.svc.core, **kw)


async def test_open_stt_follows_connor_for_known_english(make):
    env = await make()
    assert open_for(env, language="en").id == "parakeet_gpu"


@pytest.mark.parametrize("language", ["ja", ""])
async def test_open_stt_is_whisper_for_anything_else(make, language):
    env = await make()
    assert open_for(env, language=language).id == "whisper"


async def test_open_stt_falls_down_the_list(make):
    env = await make(installed=False, cpu_installed=True)
    assert open_for(env, engine="parakeet_gpu", language="en").id == "parakeet"
    env.cpu = False
    assert open_for(env, engine="parakeet_gpu", language="en").id == "whisper"


async def test_open_stt_keeps_the_cpu_engine_for_those_who_chose_it(make):
    env = await make(cpu_installed=True, engine="whisper")
    assert open_for(env, engine="parakeet", language="en").id == "parakeet"


async def test_the_stt_holds_the_engine_and_refuses_other_languages(make):
    env = await make(engine="whisper")
    stt = open_for(env, engine="parakeet_gpu", language="en")
    assert isinstance(stt, local_stt.SpeechToText) and stt.ready() == (True, "")
    await asyncio.to_thread(stt.load)
    assert env.gpu.ready and env.svc.pgpu.users
    env.gpu.script = [("hello there", None)]
    r = await asyncio.to_thread(stt.transcribe, AUDIO, language="en", speech_s=0.5)
    assert r.text == "hello there" and env.gpu.calls[-1]["private"] is True
    with pytest.raises(RuntimeError):
        await asyncio.to_thread(stt.transcribe, AUDIO, language="ja")
    await asyncio.to_thread(stt.close)
    assert not env.svc.pgpu.users and env.gpu.unloads == 1


async def test_a_session_keeps_its_lines_when_the_server_fails(make):
    env = await make(cpu_installed=True, engine="whisper")
    stt = open_for(env, engine="parakeet_gpu", language="en")
    await asyncio.to_thread(stt.load)
    env.gpu.fail = "gone"
    env.cpu_engine.script = [("this line", None), ("the next line", None)]
    a = await asyncio.to_thread(stt.transcribe, AUDIO, language="en")
    b = await asyncio.to_thread(stt.transcribe, AUDIO, language="en")
    assert (a.text, b.text) == ("this line", "the next line")
    assert notices(env) == ["Parakeet GPU failed - using Parakeet CPU"] and len(env.gpu.calls) == 1
    assert env.svc._parakeet_users
    await asyncio.to_thread(stt.close)
    assert not env.svc._parakeet_users and not env.svc.pgpu.users


async def test_a_session_wakes_an_idle_server(make):
    env = await make(engine="whisper")
    stt = open_for(env, engine="parakeet_gpu", language="en")
    await asyncio.to_thread(stt.load)
    env.gpu.ready = False                                      # it died on its own
    env.gpu.script = [("hello", None)]
    r = await asyncio.to_thread(stt.transcribe, AUDIO, language="en")
    assert r.text == "hello" and env.gpu.loads == 2
    await asyncio.to_thread(stt.close)
