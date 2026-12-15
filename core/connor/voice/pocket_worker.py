"""The Pocket TTS worker: a small program Connor runs with the PYTHON OF POCKET'S OWN FOLDER, never its own.

    <tools>\\pocket-tts\\venv\\Scripts\\python.exe -I -X utf8 pocket_worker.py

It is not imported by Connor (tts_pocket.py starts it as a child process, hidden, in a kill-on-close job object)
and it imports nothing of Connor's: only the standard library, numpy and pocket_tts, which the other packages in
that folder bring. pocket_requirements.txt pins them.

* No network. The worker never opens a connection: HF_HUB_OFFLINE is set, it loads the weights through a config
  written next to them (the packaged english.yaml with local paths), and a guard turns any connect into an error.
* No port, no firewall prompt. Connor talks to it over the pipes: stdin, and stdout; stderr goes to Connor's log
  (it never holds the text being spoken).
* Only voice STATES are loaded (safetensors: plain tensors, no pickle), never audio, so the ungated weights are
  enough and no Hugging Face login is ever involved. The built-in voice is a state too.
* Below normal priority, and one thread for the maths (OMP and MKL, and pocket_tts sets torch's own to one).

Pipe protocol. To the worker, one JSON object per line:
    {"op":"load","model_dir":"..."}                  once; answers ready (or error, and the worker ends)
    {"op":"voice","id":"...","path":"....safetensors"}   keeps that state under `id`; answers voice_ok or error
    {"op":"say","n":1,"voice":"<id>","text":"..."}   one sentence; audio frames, then done (or error), both with n
    {"op":"stop","n":1}                              ends that say within a frame or so (about 80 ms); done follows
    {"op":"quit"}
From the worker, frames of 1 type byte, a 4-byte little-endian length, and the payload:
    J  JSON: {"type":"ready","sample_rate":24000,"load_s":..} | {"type":"voice_ok","id":..} |
       {"type":"done","n":..,"stopped":bool,"samples":..,"first_ms":..} | {"type":"error","n":..|null,"op":..,"message":".."}
       An error's message is plain words for the user; the details go to stderr.
    A  signed 16-bit little-endian mono PCM at the model's sample rate: the audio of the say that is under way.
Every say ends in exactly one done or one error carrying its n.
"""
from __future__ import annotations

import json
import os
import queue
import struct
import sys
import threading
import time
import traceback
from collections import OrderedDict
from pathlib import Path
from typing import Any

# Before anything imports torch: one thread for the maths, nothing from the network.
for _k, _v in (("OMP_NUM_THREADS", "1"), ("MKL_NUM_THREADS", "1"), ("HF_HUB_OFFLINE", "1"),
               ("HF_HUB_DISABLE_TELEMETRY", "1"), ("TRANSFORMERS_OFFLINE", "1")):
    os.environ.setdefault(_k, _v)

VERSION = 1
MAX_LINE = 1 << 20            # one command line
POLL_S = 0.01                 # how often stdin is looked at (Windows); the longest a stop waits to be heard
MAX_TEXT = 2000               # characters in one say
MAX_STATE_BYTES = 64 << 20    # a voice state: about 19 MB for 30 s
MAX_VOICES = 6                # states kept; the least recently used is let go
BELOW_NORMAL = 0x00004000     # Windows BELOW_NORMAL_PRIORITY_CLASS


def log(msg: str) -> None:
    """To stderr, which Connor writes to its log. Never the text of a sentence."""
    try:
        sys.stderr.write(f"pocket worker: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


# --------------------------------------------------------------------------- the process
def lower_priority() -> None:
    """Below normal, so a sentence being spoken never takes the CPU from the game or the VR compositor."""
    try:
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            if not k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL):
                log("couldn't lower the priority")
        else:
            os.nice(5)
    except Exception as e:
        log(f"couldn't lower the priority: {type(e).__name__}")


def block_network() -> None:
    """A guard, not the only defence (the offline switches are): any attempt to connect fails here."""
    import socket

    def refuse(*a, **k):
        raise OSError("Pocket's speech worker never uses the network.")

    socket.socket.connect = refuse                  # type: ignore[method-assign]
    socket.socket.connect_ex = refuse               # type: ignore[method-assign]
    socket.getaddrinfo = refuse                     # type: ignore[assignment]
    socket.create_connection = refuse               # type: ignore[assignment]


class Frames:
    """The binary frames on the real stdout. Nothing else may write there, so the descriptor is copied
    and fd 1 is pointed at stderr: a stray print, or a library's, can't corrupt a frame."""

    def __init__(self) -> None:
        self._out = os.fdopen(os.dup(1), "wb", buffering=0)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        self._lock = threading.Lock()

    def send(self, kind: bytes, payload: bytes) -> None:
        data = kind + struct.pack("<I", len(payload)) + payload
        with self._lock:
            try:
                self._out.write(data)
            except (BrokenPipeError, OSError):          # Connor is gone
                os._exit(0)

    def json(self, **obj) -> None:
        self.send(b"J", json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii"))

    def audio(self, pcm: bytes) -> None:
        self.send(b"A", pcm)


# --------------------------------------------------------------------------- commands in
class Commands:
    """stdin, read on its own thread so that a stop is heard while a sentence is being generated. A stop
    sets the event of the say it names; everything else is queued for the main thread."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._current: tuple[int, threading.Event] | None = None
        self._stopped: set[int] = set()                  # stops that arrived before their say began

    def start(self) -> None:
        threading.Thread(target=self._read, daemon=True, name="stdin").start()

    @staticmethod
    def _chunks():
        """The bytes of stdin as they come, until Connor closes the pipe.

        On Windows a thread parked in a blocking read of the stdin pipe stalls the main thread's `import numpy`
        (and torch) for good: loading a DLL waits behind the pending read of the same handle. Seen with a real
        install: the model never loaded while Connor kept its end open. So the pipe is polled instead
        (PeekNamedPipe), and read only when there is something in it."""
        peek = None
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetStdHandle.restype = ctypes.c_void_p
            k32.PeekNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
            handle = k32.GetStdHandle(-10)

            def peek() -> int | None:                    # bytes waiting; None: the other end is closed
                avail = ctypes.c_uint32(0)
                if k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
                    return int(avail.value)
                if ctypes.get_last_error() == 109:       # ERROR_BROKEN_PIPE
                    return None
                raise OSError("not a pipe")              # a console or a file: read it the plain way
        while True:
            if peek is not None:
                try:
                    n = peek()
                except OSError:
                    peek = None
                    continue
                if n is None:
                    return
                if n == 0:
                    time.sleep(POLL_S)
                    continue
            try:
                data = os.read(0, 1 << 16)
            except OSError:
                return
            if not data:
                return
            yield data

    def _read(self) -> None:
        buf = b""
        for data in self._chunks():
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._line(line)
            if len(buf) > MAX_LINE:
                log("a command line was too long")
                buf = b""
        self._stop_current()                              # Connor closed the pipe: finish
        self.q.put({"op": "quit"})

    def _line(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("not an object")
        except ValueError:
            if line.strip():
                log("a command line wasn't JSON")
            return
        if msg.get("op") == "stop":
            self._stop(msg.get("n"))
        else:
            self.q.put(msg)

    def _stop(self, n) -> None:
        if not isinstance(n, int):
            return
        with self._lock:
            if self._current is not None and self._current[0] == n:
                self._current[1].set()
            else:
                self._stopped.add(n)
                if len(self._stopped) > 64:
                    self._stopped = {m for m in self._stopped if m >= n - 8}

    def _stop_current(self) -> None:
        with self._lock:
            if self._current is not None:
                self._current[1].set()

    def begin(self, n: int) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._current = (n, ev)
            if n in self._stopped:
                self._stopped.discard(n)
                ev.set()
        return ev

    def end(self) -> None:
        with self._lock:
            self._current = None


# --------------------------------------------------------------------------- the model
def pcm16(chunk) -> bytes:
    import numpy as np
    a = np.asarray(chunk, dtype=np.float32).reshape(-1)
    return (np.clip(a, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class Engine:
    def __init__(self, out: Frames, cmds: Commands) -> None:
        self.out, self.cmds = out, cmds
        self.model: Any = None
        self.voices: OrderedDict[str, object] = OrderedDict()

    def load(self, model_dir: str) -> None:
        t0 = time.perf_counter()
        d = Path(model_dir)
        weights, tokenizer = d / "model.safetensors", d / "tokenizer.json"
        for p in (weights, tokenizer):
            if not p.is_file():
                raise FileNotFoundError(p.name)
        import yaml
        from pocket_tts import TTSModel  # pyright: ignore[reportMissingImports]
        from pocket_tts.utils.config import CONFIGS_DIR  # pyright: ignore[reportMissingImports]
        cfg = yaml.safe_load((Path(CONFIGS_DIR) / "english.yaml").read_text(encoding="utf-8"))
        cfg["weights_path"] = str(weights)                         # the ungated file: no login, no network
        cfg.pop("weights_path_without_voice_cloning", None)
        cfg["flow_lm"]["lookup_table"]["tokenizer_path"] = str(tokenizer)
        text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
        path = d / "english-local.yaml"
        try:
            path.write_text(text, encoding="utf-8")
        except OSError:
            import tempfile
            path = Path(tempfile.mkdtemp(prefix="pocket-")) / "english-local.yaml"
            path.write_text(text, encoding="utf-8")
        model = TTSModel.load_model(config=str(path))
        model.has_voice_cloning = False        # states only: a voice is never made from audio here
        self.model = model
        self.out.json(type="ready", version=VERSION, sample_rate=int(model.sample_rate),
                      load_s=round(time.perf_counter() - t0, 2))

    def voice(self, vid: str, path: str) -> None:
        p = Path(path)
        if p.suffix.lower() != ".safetensors" or not p.is_file():
            raise FileNotFoundError("voice state")
        if p.stat().st_size > MAX_STATE_BYTES:
            raise ValueError("voice state too big")
        state = self.model.get_state_for_audio_prompt(p)
        self.voices.pop(vid, None)
        self.voices[vid] = state
        while len(self.voices) > MAX_VOICES:
            self.voices.popitem(last=False)
        self.out.json(type="voice_ok", id=vid)

    def say(self, n: int, vid: str, text: str) -> None:
        ev = self.cmds.begin(n)
        t0 = time.perf_counter()
        first_ms = None
        samples = 0
        try:
            state = self.voices.get(vid)
            if state is None:
                raise LookupError("voice not loaded")
            self.voices.move_to_end(vid)
            # A stop only sets the event: the library ends the stream within a frame, and this loop goes on
            # reading it (and dropping the audio) until it has, so no thread of its is left running.
            for chunk in self.model.generate_audio_stream(state, text, copy_state=True, stop=ev):
                if ev.is_set():
                    continue
                pcm = pcm16(chunk)
                if first_ms is None:
                    first_ms = int((time.perf_counter() - t0) * 1000)
                samples += len(pcm) // 2
                self.out.audio(pcm)
        except Exception as e:
            ev.set()
            log(f"say {n} failed: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stderr)
            self.out.json(type="error", n=n, op="say", message=(
                "Pocket doesn't have that voice loaded." if isinstance(e, LookupError)
                else "Pocket stopped working on a sentence."))
        else:
            self.out.json(type="done", n=n, stopped=ev.is_set(), samples=samples, first_ms=first_ms)
        finally:
            self.cmds.end()


# --------------------------------------------------------------------------- main
def main() -> int:
    out = Frames()
    lower_priority()
    block_network()
    cmds = Commands()
    cmds.start()
    eng = Engine(out, cmds)
    while True:
        msg = cmds.q.get()
        op = msg.get("op")
        try:
            if op == "quit":
                break
            if op == "load":
                try:
                    eng.load(str(msg.get("model_dir") or ""))
                except Exception as e:
                    log(f"load failed: {type(e).__name__}: {e}")
                    traceback.print_exc(file=sys.stderr)
                    out.json(type="error", n=None, op="load", message="Pocket couldn't start.")
                    return 1
            elif eng.model is None:
                out.json(type="error", n=msg.get("n"), op=op, message="Pocket isn't loaded yet.")
            elif op == "voice":
                try:
                    eng.voice(str(msg.get("id") or ""), str(msg.get("path") or ""))
                except Exception as e:
                    log(f"voice failed: {type(e).__name__}: {e}")
                    out.json(type="error", n=None, op="voice", id=str(msg.get("id") or ""),
                             message="Pocket couldn't read that voice.")
            elif op == "say":
                n, text = msg.get("n"), str(msg.get("text") or "").strip()
                if not isinstance(n, int) or not text or len(text) > MAX_TEXT:
                    out.json(type="error", n=n if isinstance(n, int) else None, op="say",
                             message="Pocket was given nothing it could say.")
                else:
                    eng.say(n, str(msg.get("voice") or ""), text)
            else:
                log(f"unknown command {op!r}")
        except Exception as e:                      # never let one command end the worker
            log(f"{op} failed: {type(e).__name__}: {e}")
            out.json(type="error", n=msg.get("n") if isinstance(msg.get("n"), int) else None, op=op,
                     message="Pocket hit a problem.")
    return 0


if __name__ == "__main__":
    code = main()
    try:
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)          # no waiting for library threads, and no teardown crash of the native libraries
