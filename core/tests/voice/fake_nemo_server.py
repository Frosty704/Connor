"""Stands in for `nemo-speech serve`, so NemoServer's process handling and HTTP run for real with no model.

    python fake_nemo_server.py <port> <ok|die|never_ready|error> <key from NEMO_SPEECH_HTTP_API_KEY>

die exits at once, never_ready answers 503 on /ready, error answers 500 on a transcription. Writes the last
request's headers and whether it held a WAV to the file named by $FAKE_NEMO_LOG."""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

port, mode = int(sys.argv[1]), sys.argv[2]
if mode == "die":
    print("failed to initialize CUDA", file=sys.stderr, flush=True)
    sys.exit(1)
KEY = os.environ.get("NEMO_SPEECH_HTTP_API_KEY", "")


class H(BaseHTTPRequestHandler):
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
        self._json(503 if mode == "never_ready" else 200, {"ready": mode != "never_ready"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self._json(401, {"error": {"message": "no"}})
            return
        log = os.environ.get("FAKE_NEMO_LOG")
        if log:
            with open(log, "w", encoding="utf-8") as fp:
                json.dump({"wav": b"RIFF" in body and b"WAVEfmt " in body, "verbose": b"verbose_json" in body}, fp)
        if mode == "error":
            self._json(500, {"error": {"message": "out of memory"}})
            return
        self._json(200, {"text": "hello there", "words": [{"word": "hello", "start": 0.1, "end": 0.3},
                                                         {"word": "there", "start": 0.4, "end": 0.6}]})


HTTPServer(("127.0.0.1", port), H).serve_forever()
