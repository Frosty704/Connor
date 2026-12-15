"""Stands in for pocket_worker.py, so PocketTTS's process handling and pipe protocol run for real with no model.

    python fake_pocket_worker.py          (its mode is $FAKE_POCKET_MODE; its log file $FAKE_POCKET_LOG)

Standard library only. It speaks the same protocol (JSON lines in; frames of 1 type byte, 4-byte little-endian length
and a payload out). A say answers with 6 audio frames (or N when its text holds "[N]") of 1920 samples whose first two
samples are the say's n and the frame's number, 20 ms apart, so a test can tell what came from which sentence and in what order. A stop
ends the say at the next frame, as the real worker's library does.

Modes: ok | die_on_load | error_on_load | slow_load | die_on_say | hang_on_say | ignore_stop | error_on_say | bad_voice.
Every command it gets, and its own start (with the environment it saw), is appended as a JSON line to the log.
"""
import json
import os
import re
import struct
import sys
import threading
import time

MODE = os.environ.get("FAKE_POCKET_MODE", "ok")
LOG = os.environ.get("FAKE_POCKET_LOG")
FRAMES = int(os.environ.get("FAKE_POCKET_FRAMES", "6"))
FRAME_S = float(os.environ.get("FAKE_POCKET_FRAME_S", "0.02"))
LOAD_S = float(os.environ.get("FAKE_POCKET_LOAD_S", "0.4"))        # how long slow_load takes to answer `load`

out = os.fdopen(os.dup(1), "wb", buffering=0)
lock = threading.Lock()


def log(**kw):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(kw) + "\n")


def send(kind, payload):
    with lock:
        out.write(kind + struct.pack("<I", len(payload)) + payload)


def j(**kw):
    send(b"J", json.dumps(kw).encode())


log(start=os.getpid(), mode=MODE, env={k: os.environ.get(k) for k in (
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "HF_HUB_OFFLINE", "HF_HOME", "CONNOR_TEST_SECRET", "SOME_API_KEY", "TEMP")},
    argv=sys.argv[1:])

stops = set()
current: list = [None, None]             # n, event
q = []
cv = threading.Condition()


def reader():
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        log(cmd=msg)
        if msg.get("op") == "stop":
            with cv:
                if current[0] == msg.get("n"):
                    current[1].set()
                else:
                    stops.add(msg.get("n"))
            continue
        with cv:
            q.append(msg)
            cv.notify()
    with cv:
        q.append({"op": "quit"})
        cv.notify()


threading.Thread(target=reader, daemon=True).start()
voices = set()
while True:
    with cv:
        while not q:
            cv.wait()
        msg = q.pop(0)
    op = msg.get("op")
    if op == "quit":
        break
    if op == "load":
        if MODE == "die_on_load":
            os._exit(3)
        if MODE == "error_on_load":
            j(type="error", n=None, op="load", message="Pocket couldn't start.")
            os._exit(1)
        if MODE == "slow_load":
            time.sleep(LOAD_S)
        j(type="ready", version=1, sample_rate=24000, load_s=0.01)
    elif op == "voice":
        if MODE == "bad_voice" or not os.path.isfile(msg.get("path", "")):
            j(type="error", n=None, op="voice", id=msg.get("id"), message="Pocket couldn't read that voice.")
        else:
            voices.add(msg["id"])
            j(type="voice_ok", id=msg["id"])
    elif op == "say":
        n = msg["n"]
        ev = threading.Event()
        with cv:
            current[0], current[1] = n, ev
            if n in stops:
                ev.set()
        if MODE == "error_on_say":
            j(type="error", n=n, op="say", message="Pocket stopped working on a sentence.")
        elif MODE == "hang_on_say":
            time.sleep(60)
        else:
            sent = 0
            m = re.search(r"\[(\d+)\]", msg.get("text", ""))
            total = int(m.group(1)) if m else FRAMES          # "[200]" in the text: that many frames
            for k in range(total):
                if ev.is_set() and MODE != "ignore_stop":
                    break
                if MODE == "die_on_say" and k == 2:
                    os._exit(4)
                send(b"A", struct.pack("<hh", n, k) + b"\x00\x00" * 1918)
                sent += 1
                time.sleep(FRAME_S)
            j(type="done", n=n, stopped=ev.is_set(), samples=sent * 1920, first_ms=1)
        with cv:
            current[0] = current[1] = None
log(quit=True)
os._exit(0)
