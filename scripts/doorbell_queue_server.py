"""Local task queue receiver for Chief Cat dispatch over Tailscale.

POST /task {"title": "...", "spec": "..."} -> writes a queue file the
doorbell picks up on its next poll. GET /status -> {"ok": true}.
Binds all interfaces; reachable only via tailnet/LAN. Stdlib only.
"""
import json
import os
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ChiefCatDoorbell"
QUEUE = STATE / "local-queue"
PORT = 8766


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            pending = len(list(QUEUE.glob("*.json"))) if QUEUE.exists() else 0
            self._send(200, {"ok": True, "pending": pending})
        elif self.path == "/results":
            done = STATE / "local-done"
            items = []
            if done.exists():
                for f in sorted(done.glob("*.json"))[-10:]:
                    items.append({"file": f.name,
                                  **json.loads(f.read_text(encoding="utf-8"))})
            self._send(200, {"ok": True, "results": items})
        else:
            self._send(404, {"ok": False})

    def do_POST(self):
        if self.path != "/task":
            return self._send(404, {"ok": False})
        length = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(length) or b"{}")
        if not data.get("spec"):
            return self._send(400, {"ok": False, "error": "spec required"})
        QUEUE.mkdir(parents=True, exist_ok=True)
        name = f"{int(time.time() * 1000)}-{uuid.uuid4().hex}.json"
        temporary = QUEUE / (name + ".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, QUEUE / name)
        self._send(200, {"ok": True, "queued": name})


if __name__ == "__main__":
    QUEUE.mkdir(parents=True, exist_ok=True)
    print(f"Doorbell queue server on :{PORT}, queue={QUEUE}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
