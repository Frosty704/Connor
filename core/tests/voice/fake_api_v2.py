"""Stands in for GPT-SoVITS's api_v2.py, so GsvServer's process handling and GptSovitsTTS's HTTP run for real with no model.

    python fake_api_v2.py <port> <mode>

Answers the endpoints Connor uses: GET /openapi.json, GET /set_gpt_weights, GET /set_sovits_weights and POST /tts (a WAV
header of 44 bytes in the first chunk, then raw PCM16, as streaming_mode 2 does). Every request is appended as one JSON
line to the file named by $FAKE_GSV_LOG, and a client that goes away mid-stream is logged as {"event": "client_gone"}.
$FAKE_GSV_RATE is the sample rate in the header (default 32000), $FAKE_GSV_CHUNK the PCM bytes per chunk (default 1001: odd on purpose),
$FAKE_GSV_DELAY the pause between chunks in slow mode (default 0.2 s).

modes: ok | die (exits at once) | never_ready (503 on /openapi.json) | bad_weights (400 on the set_* calls) | bad_tts (400 on
/tts) | garbage (a header that isn't RIFF) | crash_mid_stream (dies after the first PCM chunk) | slow (0.2 s between chunks, so a
client can go away in the middle) | stall (never answers /tts)
"""
import json
import os
import struct
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

port, mode = int(sys.argv[1]), sys.argv[2]
if mode == "die":
    print("failed to initialize CUDA", file=sys.stderr, flush=True)
    sys.exit(1)
RATE = int(os.environ.get("FAKE_GSV_RATE", "32000"))
CHUNK = int(os.environ.get("FAKE_GSV_CHUNK", "1001"))
DELAY = float(os.environ.get("FAKE_GSV_DELAY", "0.2"))
LOG = os.environ.get("FAKE_GSV_LOG")


def log(d: dict) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(d) + "\n")


def header(rate: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", 0xFFFFFFFF))


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/openapi.json":
            self._json(503 if mode == "never_ready" else 200, {"openapi": "3.1.0"})
            return
        if u.path in ("/set_gpt_weights", "/set_sovits_weights"):
            log({"method": "GET", "path": u.path, "weights_path": (q.get("weights_path") or [""])[0]})
            if mode == "bad_weights":
                self._json(400, {"message": "change weight failed", "Exception": "no such file"})
            else:
                self._json(200, {"message": "success"})
            return
        self._json(404, {"message": "no"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if self.path != "/tts":
            self._json(404, {"message": "no"})
            return
        log({"method": "POST", "path": "/tts", "body": body})
        if mode == "bad_tts":
            self._json(400, {"message": "tts failed", "Exception": "boom"})
            return
        if mode == "stall":
            time.sleep(120)
            return
        words = max(1, len(str(body.get("text", "")).split()))
        pcm = b"\x01\x02" * int(RATE * 0.3 * words)               # 0.3 s a word
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def send(data: bytes) -> None:
            self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
            self.wfile.flush()
        try:
            send(b"XXXX" + header(RATE)[4:] if mode == "garbage" else header(RATE))
            for i in range(0, len(pcm), CHUNK):
                send(pcm[i:i + CHUNK])
                if mode == "crash_mid_stream":
                    os._exit(1)
                if mode == "slow":
                    time.sleep(DELAY)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            log({"event": "client_gone"})


ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
