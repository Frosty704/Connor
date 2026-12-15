"""Stands in for llama-server in tests: fake_llama_server.py <port> <ok|never_healthy|die>.
Answers /health, and echoes what a request carried back as JSON in the reply text, in the shape of
the route it came to: /completion or /v1/chat/completions."""
import http.server
import json
import os
import sys

PORT, MODE = int(sys.argv[1]), sys.argv[2]
if MODE == "die":
    print("model file is broken", file=sys.stderr)
    sys.exit(3)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(503 if MODE == "never_healthy" else 200, {"status": "ok"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen = {"path": self.path, "body": body, "auth": self.headers.get("Authorization"),
                "key_env": os.environ.get("LLAMA_API_KEY")}
        if self.path == "/v1/chat/completions":
            self._send(200, {"choices": [{"message": {"content": json.dumps(seen)}}]})
        else:
            self._send(200, {"content": json.dumps(seen)})


http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
