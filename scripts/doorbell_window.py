"""Visible front window for the Chief Cat doorbell session.

Serves http://127.0.0.1:8765 showing the dedicated Codex session dialogue
live (from its rollout file), with an intervention box that posts a comment
to the latest chief-cat issue (Codex reads all comments each task).
Stdlib only. Localhost only.
"""
import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = "Gdi01d/orca-codex-sample"
STATE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ChiefCatDoorbell"
PORT = 8765

HTML = """<!doctype html><html lang=zh-Hant><meta charset=utf-8>
<title>Chief Cat × Codex 前台窗口</title>
<style>body{font-family:system-ui;margin:0;background:#111;color:#eee}
#log{padding:16px 16px 110px;max-width:900px;margin:auto}
.msg{margin:10px 0;padding:10px 14px;border-radius:12px;white-space:pre-wrap;word-break:break-word}
.user{background:#1d3a5f}.assistant{background:#222}.sys{background:#333;color:#aaa;font-size:13px}
#bar{position:fixed;bottom:0;left:0;right:0;background:#1a1a1a;padding:12px;display:flex;gap:8px}
#txt{flex:1;padding:10px;border-radius:8px;border:1px solid #444;background:#222;color:#eee}
button{padding:10px 18px;border-radius:8px;border:0;background:#2f6fed;color:#fff;cursor:pointer}
h3{max-width:900px;margin:16px auto 0;padding:0 16px}</style>
<h3>Chief Cat × Codex 前台窗口（即時對話，可介入）</h3><div id=log></div>
<div id=bar><input id=txt placeholder="介入一句話，回車發送（Codex 下一輪讀到；急停寫：停）">
<button onclick=send()>發送</button></div>
<script>
let n=0;
async function poll(){try{let r=await fetch('/api/messages');let d=await r.json();
 if(d.length!==n){n=d.length;let log=document.getElementById('log');log.innerHTML='';
  for(let m of d){let div=document.createElement('div');div.className='msg '+m.role;
   div.textContent=(m.role==='user'?'Chief Cat 派活：':m.role==='assistant'?'Codex：':'')+m.text;
   log.appendChild(div);}window.scrollTo(0,document.body.scrollHeight);}}catch(e){}}
async function send(){let t=document.getElementById('txt');if(!t.value.trim())return;
 await fetch('/api/intervene',{method:'POST',body:JSON.stringify({text:t.value})});
 t.value='';alert('已發送，Codex 下一輪會讀到');}
document.getElementById('txt').addEventListener('keydown',e=>{if(e.key==='Enter')send()});
poll();setInterval(poll,2000);
</script></html>"""


def session_id():
    for name in ("state.json",):
        p = STATE / name
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8")).get("session")
            except Exception:
                pass
    return None


def rollout_path(sid):
    base = Path.home() / ".codex" / "sessions"
    if not sid or not base.exists():
        return None
    hits = sorted(base.rglob(f"rollout-*-{sid}.jsonl"))
    return hits[-1] if hits else None


def messages():
    sid = session_id()
    path = rollout_path(sid)
    if not path:
        return [{"role": "sys", "text": f"找不到專用會話記錄（session={sid}），等門鈴跑一單後刷新。"}]
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        p = e.get("payload") or {}
        if e.get("type") == "response_item" and p.get("type") == "message":
            role = p.get("role")
            if role not in ("user", "assistant"):
                continue
            text = "".join(c.get("text", "") for c in p.get("content", [])
                           if isinstance(c, dict))
            # Skip injected system/AGENTS blocks; show real dialogue only.
            if role == "user" and (text.startswith("# AGENTS")
                                   or text.startswith("<environment")
                                   or text.startswith("<permissions")):
                continue
            if text.strip():
                out.append({"role": role, "text": text[:8000]})
    return out[-100:]


def intervene(text):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    # Target the doorbell's current task from state, not just the newest issue.
    number = None
    state_file = STATE / "state.json"
    if state_file.exists():
        try:
            queue = json.loads(state_file.read_text(encoding="utf-8")).get("queue", [])
            active = [q for q in queue if q.get("status") != "done"]
            if active:
                number = active[-1]["number"]
        except Exception:
            pass
    if number is None:
        r = subprocess.run(
            ["gh", "issue", "list", "--repo", REPO, "--label", "chief-cat",
             "--state", "open", "--limit", "1", "--json", "number"],
            capture_output=True, text=True, encoding="utf-8", creationflags=flags)
        number = json.loads(r.stdout)[0]["number"]
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", REPO,
         "--body", f"主人介入：{text}"],
        capture_output=True, text=True, encoding="utf-8", creationflags=flags)
    return number


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/api/messages":
            body = json.dumps(messages(), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
        else:
            body = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(length) or b"{}")
        number = intervene(data.get("text", ""))
        body = json.dumps({"ok": True, "issue": number}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"Doorbell window: http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
