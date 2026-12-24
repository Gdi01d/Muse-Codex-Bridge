# muse-codex-bridge | Author: Gdi01d
"""Authenticated local bridge API; runtime state is never stored in the checkout."""
import argparse
import contextlib
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ipaddress
import os
import re
import secrets
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import traceback
import time
from urllib.parse import parse_qs, urlsplit
import uuid
import urllib.request

VERSION = "0.1.0-rc.11"
RELEASE_URL = "https://api.github.com/repos/" + "Gdi" + "01d/Muse-Codex-Bridge/releases/latest"
UPDATE_CACHE_SECONDS = 86400

def is_newer_release(latest, current=VERSION):
    def key(value):
        m = re.fullmatch(r"(?:v)?(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?", str(value or ""))
        if not m: return None
        a,b,c,d=(int(x) if x is not None else None for x in m.groups())
        return (a,b,c,0 if d is None else 1,-1 if d is None else d)
    n,l=key(latest),key(current)
    return n is not None and l is not None and n > l

def release_update(root):
    cache = root / "release-cache.json"
    latest = None
    url = None
    try:
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if time.time() - cached["checked_at"] < UPDATE_CACHE_SECONDS and not is_newer_release(VERSION, cached.get("latest_version")):
            latest, url = cached.get("latest_version"), cached.get("update_url")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if latest is None:
        try:
            req = urllib.request.Request(RELEASE_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "Muse-Codex-Bridge"})
            with urllib.request.urlopen(req, timeout=3) as response:
                data = json.load(response)
            latest, url = data.get("tag_name", "").removeprefix("v"), data.get("html_url")
            save(cache, {"checked_at": time.time(), "latest_version": latest, "update_url": url})
        except Exception:
            try:
                latest, url = cached.get("latest_version"), cached.get("update_url")
            except (UnboundLocalError, AttributeError):
                latest, url = None, None
    return {"version": VERSION, "latest_version": latest, "update_url": url,
            "update_available": is_newer_release(latest)}

from chief_cat_doorbell import save, now, claim
from doorbell_scheduler import validate

STATE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MuseCodexBridge"
QUEUE = STATE / "local-queue"
CWD = str(Path.cwd())
PORT = 8766
EVENT_LOCK = threading.Condition()
MUTATION_LOCK = threading.Lock()


def tailscale_status():
    result = {"installed": False, "logged_in": False, "address": None, "ready": False, "download_url": "https://tailscale.com/download"}
    addresses = []
    try: addresses.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError: pass
    try:
        text = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=3).stdout
        addresses.extend(re.findall(r"(?<!\d)(100\.(?:6[4-9]|[7-9]\d|1\d\d)\.\d{1,3}\.\d{1,3})(?!\d)", text))
    except Exception: pass
    address = next((a for a in addresses if ipaddress.ip_address(a) in ipaddress.ip_network("100.64.0.0/10")), None)
    if address: result.update(installed=True, logged_in=True, address=address, ready=True)
    else: result["installed"] = bool(shutil.which("tailscale"))
    return result
def console_title(task):
    # A submitter-provided display label, never the task prompt or a report body.
    title = task.get("title")
    return " ".join(title.split())[:100] if isinstance(title, str) else ""


def queue_visibility(root, workspace):
    """Explain persisted scheduling constraints; never claim live execution from files."""
    from doorbell_scheduler import workspace_key, NATIVE_TERMINAL_STATES
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))
    journals = {}
    uncertain = set()
    for path in (root / "local-pending").glob("*.json"):
        journal = read(path)
        if journal.get("effects_unknown") or journal.get("effects_running"):
            uncertain.add(path.name)
        if path.name in uncertain or not (root / "local-done" / path.name).exists():
            journals[path.name] = journal
    registry = root / "appserver-projects.json"
    projects = read(registry) if registry.exists() else {}
    tasks = [(p.name, read(p)) for p in (root / "local-queue").glob("*.json")
             if not (root / "local-done" / p.name).exists()]
    tasks.sort(key=lambda pair: (-pair[1].get("priority", 0), pair[0]))
    result = []
    for name, task in tasks:
        own = journals.get(name, {})
        if own.get("status") == "running" and name not in uncertain:
            continue
        project = task.get("project", workspace)
        key = workspace_key(task.get("workspace", workspace))
        thread_id = task.get("thread_id") or projects.get(project, {}).get("thread_id")
        blockers = []
        reasons = []
        if (root / "STOP").exists(): reasons.append("常駐已停止")
        if (root / "PAUSE").exists(): reasons.append("排程已暫停")
        if own:
            reasons.append("等待會話寫入權或重試時間" if own.get("status") in
                           {"waiting_writer", "writer_attention"} else "已有執行紀錄，等待結果對帳")
        for other, item in journals.items():
            if other != name and (item.get("project") == project or
                    (item.get("workspace") and workspace_key(item["workspace"]) == key)):
                blockers.append({"task_id": other, "project": item.get("project"),
                                 "workspace": item.get("workspace"), "thread_id": item.get("thread_id"),
                                 "scope": "project" if item.get("project") == project else "workspace",
                                 **({"reason": "effects_unreconciled"} if other in uncertain else {})})
                reasons.append("前單外部效果尚未對帳；為避免重複執行而保留鎖"
                               if other in uncertain else "同項目或同工作區前單尚未釋放")
        for alias, record in projects.items():
            receipt = record.get("native_submission")
            if (alias == project or (record.get("workspace") and workspace_key(record["workspace"]) == key)) and (
                    record.get("rotation_attention") or
                    (receipt and receipt.get("state") not in NATIVE_TERMINAL_STATES)):
                blockers.append({"project": alias, "workspace": record.get("workspace"),
                                 "thread_id": record.get("thread_id"), "scope": "project_binding"})
                reasons.append("項目綁定仍有未對帳提交或換窗待處理")
        for other, item in journals.items():
            if (other != name and thread_id and item.get("thread_id") == thread_id
                    and not (root / "local-done" / other).exists()):
                blockers.append({"task_id": other, "project": item.get("project"),
                                 "workspace": item.get("workspace"), "thread_id": thread_id,
                                 "scope": "session"})
                reasons.append("同會話前單尚未釋放；會話寫入權需由執行端確認")
        if sum(j.get("status") == "running" and not (root / "local-done" / name).exists()
               for name, j in journals.items()) >= 2:
            reasons.append("兩個執行名額已有執行紀錄")
        result.append({"task_id": name, "position": len(result) + 1,
                       "position_basis": "priority_then_task_id_not_start_guarantee",
                       "project": project, "workspace": task.get("workspace", workspace),
                       "display_title": task.get("title") or "未命名任務",
                       "accepted_at": task.get("accepted_at"),
                       "thread_id": thread_id, "blockers": blockers,
                       "cancel_requested": (root / "local-cancel" / name).exists(),
                       "waiting_for": reasons or ["等待排程器下一次檢查；尚未確認啟動"]})
    return result


def load_auth_verifiers(path):
    try:
        raw = Path(path).read_bytes()
        verifiers = raw.decode("ascii").splitlines()
        if (not 1 <= len(verifiers) <= 2 or len(set(verifiers)) != len(verifiers)
                or any(len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
                       for value in verifiers)):
            raise ValueError
    except (OSError, UnicodeError, ValueError):
        raise ValueError("驗證器配置不可用") from None
    return verifiers, hashlib.sha256(raw).hexdigest()


def journal_quarantine(root, offset, line):
    """Only an explicitly recorded exact byte range may be skipped, never arbitrary bad JSON."""
    digest = hashlib.sha256(line).hexdigest()
    marker = root / "events" / "quarantine" / (str(offset) + "-" + digest + ".json")
    if not marker.exists():
        return False
    record = json.loads(marker.read_text(encoding="utf-8"))
    return record == {"start": offset, "end": offset + len(line), "sha256": digest,
                      "reason": "interrupted_tail", "needs_attention": True}


def seal_journal_tail(root, path):
    """Preserve every original byte. Seal a torn final line, with a durable hash receipt first.

    Caller holds EVENT_LOCK. Invalid interior lines are never skipped or repaired.
    No truncation/deletion, and valid prior event offsets remain unchanged.
    """
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("rb") as stream:
        stream.seek(-1, os.SEEK_END)
        if stream.read(1) == b"\n":
            return
        position = stream.tell()
        chunks = []
        while position:
            start = max(0, position - 65536)
            stream.seek(start)
            chunk = stream.read(position - start)
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                chunks.append(chunk[newline + 1:])
                offset = start + newline + 1
                break
            chunks.append(chunk)
            position = start
        else:
            offset = 0
        line = b"".join(reversed(chunks)) + b"\n"
    try:
        if not isinstance(json.loads(line), dict):
            raise ValueError("event must be object")
    except (ValueError, UnicodeError):
        directory = root / "events" / "quarantine"
        directory.mkdir(exist_ok=True)
        digest = hashlib.sha256(line).hexdigest()
        marker = directory / (str(offset) + "-" + digest + ".json")
        save(marker, {"start": offset, "end": offset + len(line), "sha256": digest,
                      "reason": "interrupted_tail", "needs_attention": True})
        with marker.open("r+b") as receipt:
            os.fsync(receipt.fileno())
    with path.open("ab") as stream:
        stream.write(b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def append_event(root, task_id, kind, value, *, return_event_id=False):
    directory = root / "events"
    directory.mkdir(exist_ok=True)
    with EVENT_LOCK:
        path = directory / "stream.jsonl"
        seal_journal_tail(root, path)
        offset = path.stat().st_size if path.exists() else 0
        # A task has one immutable terminal event. Return its original identity on replay.
        # The listener/queue OS locks ensure a single writer process for this state dir.
        if kind in {"task/completed", "task/report_recovered"} and path.exists():
            with path.open("rb") as existing:
                while True:
                    start = existing.tell()
                    line = existing.readline()
                    if not line:
                        break
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("event must be object")
                    except (ValueError, UnicodeError):
                        if journal_quarantine(root, start, line):
                            continue
                        raise ValueError("事件日誌損壞；需人工核對，未跳過未知內容") from None
                    if row.get("task_id") == task_id and row.get("kind") == kind:
                        return str(start) if return_event_id else existing.tell()
        value = {"task_id": task_id, "kind": kind, "time": now(), "data": value}
        encoded = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
        with path.open("ab") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        EVENT_LOCK.notify_all()
        return str(offset) if return_event_id else offset + len(encoded)


def read_events(root, cursor, wait):
    path = root / "events" / "stream.jsonl"
    deadline = time.monotonic() + wait
    with EVENT_LOCK:
        while True:
            size = path.stat().st_size if path.exists() else 0
            if cursor > size:
                raise ValueError("事件游標超出檔案範圍")
            if size > cursor:
                with path.open("rb") as stream:
                    if cursor:
                        stream.seek(cursor - 1)
                        if stream.read(1) != b"\n":
                            raise ValueError("事件游標必須使用上次返回的 cursor")
                    stream.seek(cursor)
                    rows = []
                    for _ in range(256):
                        if stream.tell() >= size:
                            break
                        offset = stream.tell()
                        line = stream.readline()
                        try:
                            if not line.endswith(b"\n"):
                                raise ValueError("incomplete event tail")
                            row = json.loads(line)
                            if not isinstance(row, dict):
                                raise ValueError("event must be object")
                        except (ValueError, UnicodeError):
                            if journal_quarantine(root, offset, line):
                                continue
                            raise ValueError("事件日誌損壞；需人工核對，未跳過未知內容") from None
                        # Stable within this append-only log, including replay after restart.
                        # The receiver persists each batch before acknowledging this cursor.
                        rows.append({**row, "event_id": str(offset), "cursor": stream.tell()})
                    return {"events": rows, "cursor": stream.tell()}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"events": [], "cursor": cursor}
            EVENT_LOCK.wait(min(remaining, .25))


def inspect_codex(method, params, workspace):
    from doorbell_appserver import Client, initialize
    executable = shutil.which("codex.cmd" if os.name == "nt" else "codex")
    if not executable:
        raise ValueError("找不到 codex；沒有切換替代模型")
    client = Client([executable, "app-server", "--stdio"], 15, workspace)
    try:
        initialize(client)
        return client.request(method, params)
    finally:
        client.close()


def resolve_thread(reference, workspace):
    thread_id = reference.strip().removeprefix("codex://threads/") if isinstance(reference, str) else ""
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id):
        raise ValueError("Codex 會話 ID 格式不符")
    response = inspect_codex("thread/read", {"threadId": thread_id, "includeTurns": False}, workspace)
    thread = response.get("thread") or {}
    if thread.get("id") != thread_id:
        raise ValueError("Codex 未回傳相符的會話 ID")
    return {key: thread.get(key) for key in
            ("id", "cwd", "projectId", "model", "reasoningEffort", "status")} | {
        "preview": str(thread.get("preview") or "")[:240]}


def pairing_record(root):
    return root / "pairing.json"


def issue_pairing(root, *, force=False):
    existing = None
    try:
        existing = json.loads(pairing_record(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    now_ts = time.time()
    if not force and existing and existing.get("expires_at", 0) > now_ts and not existing.get("used"):
        return existing
    record = {"code": f"{secrets.randbelow(1000000):06d}", "expires_at": now_ts + 600,
              "used": False, "attempts": 0}
    if existing and existing.get("exchanged_at"):
        record["exchanged_at"] = existing["exchanged_at"]
    save(pairing_record(root), record)
    return record


def pairing_status(root, address):
    try:
        record = json.loads(pairing_record(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    if record and record.get("used"):
        return {"connected": True, "code": None, "api_address": address}
    if record and record.get("expires_at", 0) > time.time():
        return {"connected": bool(record.get("exchanged_at")), "code": record.get("code"), "expires_at": record.get("expires_at"),
                "api_address": address}
    if record and record.get("exchanged_at"):
        return {"connected": True, "code": None, "api_address": address}
    return {"connected": False, "code": None, "api_address": address, **({"expired": True} if record else {})}


def exchange_pairing(root, verifier_path, code):
    with MUTATION_LOCK:
        try:
            record = json.loads(pairing_record(root).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("配對碼不存在或已失效")
        if record.get("used") or time.time() >= record.get("expires_at", 0):
            raise ValueError("配對碼已失效")
        record["attempts"] = int(record.get("attempts", 0)) + 1
        if record["attempts"] > 5 or not re.fullmatch(r"[0-9]{6}", code) or not hmac.compare_digest(code, record["code"]):
            save(pairing_record(root), record)
            raise ValueError("配對碼不正確或嘗試次數已達上限")
        key = secrets.token_urlsafe(32)
        raw = Path(verifier_path).read_bytes()
        lines = raw.decode("ascii").splitlines()
        if len(lines) >= 2:
            raise ValueError("目前已有待輪替密鑰，請稍後再試")
        with Path(verifier_path).open("ab") as stream:
            if not raw.endswith(b"\n"):
                stream.write(b"\n")
            stream.write((hashlib.sha256(key.encode()).hexdigest() + "\n").encode("ascii"))
        record.update(used=True, exchanged_at=now(), code="******")
        save(pairing_record(root), record)
        return key


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # A disconnected long-poll / keep-alive socket is not a failed task.
            # The append-only journal remains available at the same cursor.
            self.close_connection = True

    @property
    def root(self):
        return getattr(self.server, "state_dir", STATE)

    @property
    def workspace(self):
        return getattr(self.server, "workspace", CWD)

    def _send(self, code, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True  # Durable events can be read after reconnect.

    def authorized(self):
        # No ambient-cookie authentication and no CORS: websites cannot dispatch.
        if self.headers.get("Origin") and self.headers["Origin"] != f"http://{self.headers.get('Host')}":
            self._send(403, {"error": "拒絕跨站請求"})
            return False
        # Local console trust is read-only. Require the actual loopback bind,
        # exact Host, and a same-origin browser fetch (no CORS or cookies).
        bound, port = self.server.server_address[:2]
        if (getattr(self.server, "local_console_trust", False)
                and bound == self.client_address[0] == "127.0.0.1"
                and self.headers.get("Host") == f"127.0.0.1:{port}"
                and self.headers.get("Sec-Fetch-Site") == "same-origin"
                and self.headers.get("X-Muse-Console") == "local-read"
                and ((self.command == "GET" and urlsplit(self.path).path in {"/status", "/projects", "/results", "/pairing", "/context/settings"})
                     or (self.command == "POST" and urlsplit(self.path).path in {"/pairing/new", "/context/settings"}
                         and self.headers.get("Origin") in (None, f"http://127.0.0.1:{port}")))):
            return True
        verifier_path = getattr(self.server, "verifier_path", None)
        if verifier_path is not None:
            try:
                verifiers, revision = load_auth_verifiers(verifier_path)
            except ValueError:
                self._send(503, {"error": "驗證器配置不可用"})
                return False
        else:
            verifier = getattr(self.server, "auth_verifier", None)
            if verifier is None:  # In-process test server only; main requires a file.
                return self.client_address[0] == "127.0.0.1"
            verifiers = [verifier]
        auth = self.headers.get("Authorization", "")
        actual = hashlib.sha256(auth[7:].encode()).hexdigest() if auth.startswith("Bearer ") else ""
        matches = [hmac.compare_digest(actual, verifier) for verifier in verifiers]
        if not actual or not any(matches):
            self._send(401, {"error": "需要橋接器密鑰；只在本機輸入，不要貼到對話"})
            return False
        if (verifier_path is not None and len(matches) == 2 and matches[1]
                and self.command == "GET" and urlsplit(self.path).path == "/status"
                and getattr(self.server, "state_dir", None) is not None):
            try:
                with MUTATION_LOCK:
                    save(self.server.state_dir / "auth-staged-receipt.json", {
                        "time": now(), "client_address": self.client_address[0],
                        "path": "/status", "slot": "staged", "verifier_revision": revision,
                    })
            except OSError:
                self._send(503, {"error": "驗證器配置不可用"})
                return False
        return True

    def task(self, data, *, allow_pending=False):
        name = data.get("task_id")
        if not isinstance(name, str) or not name.endswith(".json") or any(c in name for c in "/\\:") or name in {".json", "..json"}:
            raise ValueError("task_id 無效")
        directories = ("local-queue", "local-done", "local-pending") if allow_pending else ("local-queue", "local-done")
        if not any((self.root / directory / name).exists() for directory in directories):
            raise FileNotFoundError("找不到任務")
        return name

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            from doorbell_window import HTML
            body = HTML.replace("/* LOCAL_CONSOLE */ false", "true" if getattr(self.server, "local_console_trust", False) else "false").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.authorized():
            return
        query = parse_qs(url.query, keep_blank_values=True)
        try:
            if url.path == "/pairing":
                self._send(200, pairing_status(self.root, getattr(self.server, "bridge_address", "")))
            elif url.path == "/context/settings":
                from doorbell_context import settings_snapshot
                self._send(200, settings_snapshot(self.root))
            elif url.path == "/context":
                from doorbell_context import snapshot
                self._send(200, snapshot(self.root, query.get("thread_id", [""])[0]))
            elif url.path == "/adopt/resolve":
                self._send(200, {"thread": resolve_thread(query.get("thread", [""])[0], self.workspace)})
            elif url.path == "/task/progress":
                from doorbell_reports import public, read
                name = self.task({"task_id": query.get("task_id", [None])[0]})
                path = self.root / "task-reports" / name
                if not path.exists():
                    return self._send(404, {"error": "沒有可查的匯報"})
                report = read(path)
                pending = self.root / "local-pending" / name
                record = read(pending) if pending.exists() else {}
                current = (record.get("status") == "running"
                           and not (self.root / "local-done" / name).exists()
                           and all(record.get(k) == report.get(k) for k in ("thread_id", "turn_id")))
                self._send(200, {"report": public(report), "current_turn": current})
            elif url.path == "/status":
                from doorbell_desktop import connection_status
                running = []
                waiting = []
                for path in (self.root / "local-pending").glob("*.json"):
                    item = json.loads(path.read_text(encoding="utf-8"))
                    if item.get("status") in {"running", "waiting_quota"} and not (self.root / "local-done" / path.name).exists():
                        try:
                            task = json.loads((self.root / "local-queue" / path.name).read_text(encoding="utf-8"))
                        except FileNotFoundError:
                            task = {}
                        (waiting if item.get("status") == "waiting_quota" else running).append({"task_id": path.name, **item, "display_title": console_title(task)})
                    elif item.get("status") in {"waiting_writer", "writer_attention"} and not (self.root / "local-done" / path.name).exists():
                        waiting.append({"task_id": path.name, **item})
                heartbeat = self.root / "heartbeat.json"
                beat = json.loads(heartbeat.read_text(encoding="utf-8")) if heartbeat.exists() else None
                quota_waiting = [{"task_id": p.name, **json.loads(p.read_text(encoding="utf-8"))}
                                 for p in (self.root / "local-pending").glob("*.json")
                                 if json.loads(p.read_text(encoding="utf-8")).get("status") == "waiting_quota"]
                self._send(200, {"ok": True, "paused": (self.root / "PAUSE").exists(),
                                "stopping": (self.root / "STOP").exists(), "heartbeat": beat,
                                "quota_waiting": quota_waiting,
                                "pending": len(list((self.root / "local-queue").glob("*.json"))),
                                "running": running, "waiting": waiting, "queue": queue_visibility(self.root, self.workspace),
                                "poll_seconds": 2, "slots": 2, "desktop_tools": connection_status(self.root),
                                **release_update(self.root)})
            elif url.path == "/results":
                if "task_id" in query:
                    name = self.task({"task_id": query["task_id"][0]}, allow_pending=True)
                    path = self.root / "local-done" / name
                    if not path.exists():
                        return self._send(404, {"error": "任務尚無終態結果"})
                    paths = [path]
                else:
                    paths = sorted((self.root / "local-done").glob("*.json"))[-100:]
                items = [{**json.loads(p.read_text(encoding="utf-8")), "file": p.name}
                         for p in paths]
                self._send(200, {"ok": True, "results": items})
            elif url.path == "/events":
                cursor = int(query.get("cursor", [0])[0])
                wait = float(query.get("wait", [0])[0])
                if cursor < 0 or not 0 <= wait <= 25:
                    raise ValueError("cursor >= 0；wait 0..25 秒")
                self._send(200, read_events(self.root, cursor, wait))
            elif url.path == "/projects":
                path = self.root / "appserver-projects.json"
                self._send(200, {"projects": json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}})
            elif url.path in {"/threads", "/sections", "/models"}:
                method = {"/threads": "thread/list", "/sections": "threadSection/list", "/models": "model/list"}[url.path]
                params = {"limit": 100, "cursor": query.get("cursor", [None])[0]}
                if url.path == "/threads":
                    params["cwd"] = query.get("workspace", [self.workspace])[0]
                self._send(200, inspect_codex(method, params, self.workspace))
            else:
                self._send(404, {"error": "找不到端點"})
        except FileNotFoundError as exc:
            self._send(404, {"error": str(exc)})
        except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
            self._send(400, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self):
        if urlsplit(self.path).path == "/pairing/new":
            if not (getattr(self.server, "local_console_trust", False) and
                    self.client_address[0] == "127.0.0.1" and
                    self.headers.get("Host") == f"127.0.0.1:{self.server.server_address[1]}" and
                    self.headers.get("Sec-Fetch-Site") == "same-origin" and
                    self.headers.get("Origin") in (None, f"http://127.0.0.1:{self.server.server_address[1]}") and self.headers.get("X-Muse-Console") == "local-read"):
                return self._send(401, {"error": "只能在本機控制台產生新配對碼"})
            self._send(200, issue_pairing(self.root, force=True))
            return
        if urlsplit(self.path).path == "/pair":
            try:
                length = int(self.headers.get("Content-Length", 0)); data = json.loads(self.rfile.read(length))
                verifier_path = getattr(self.server, "verifier_path", None)
                if not verifier_path: raise ValueError("橋未設定鑑權器")
                self._send(200, {"key": exchange_pairing(self.root, verifier_path, str(data.get("code", "")))})
            except (ValueError, OSError, TypeError) as exc:
                self._send(400, {"error": str(exc)})
            return
        if not self.authorized():
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 1048576:
                self.close_connection = True
                raise ValueError("JSON 大小必須是 1..1048576 bytes")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("請提交 JSON 物件")
            if urlsplit(self.path).path == "/steer" and "correction_id" in data:
                return self.desktop_correction(data)
            if urlsplit(self.path).path == "/desktop/new":
                return self.desktop_new(data)
            with MUTATION_LOCK:
                self.mutate(urlsplit(self.path).path, data)
        except FileNotFoundError as exc:
            if urlsplit(self.path).path == "/task/progress":
                return self._send(503, {"error": "進度儲存暫不可用；結果未知"})
            self._send(404, {"error": str(exc)})
        except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if urlsplit(self.path).path == "/task/progress":
                return self._send(400, {"error": "進度請求格式無效"})
            self._send(400, {"error": f"{type(exc).__name__}: {exc}"})

    def desktop_new(self, data):
        from doorbell_desktop import DesktopCreateError, record_connection, tool_json
        request_id = data.get("request_id")
        if data.get("confirmed") is not True:
            return self._send(409, {"error": "建立新對話需明確確認；未建立"})
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", request_id):
            raise ValueError("request_id 需為 1..80 個英數字、底線或連字號")
        target = data.get("target")
        if not isinstance(target, dict):
            raise ValueError("需明確指定桌面項目或 projectless 目標")
        if target.get("type") == "project" and ("projectId" not in target):
            query = target.get("name") or target.get("project") or target.get("workspace")
            registry_path = self.root / "appserver-projects.json"
            registry = json.loads(registry_path.read_text(encoding="utf-8")) if registry_path.exists() else {}
            matches = [(item.get("projectId") or item.get("id") or alias, item) for alias,item in registry.items() if query in {alias,item.get("name"),item.get("projectName"),item.get("cwd"),item.get("workspace")} ]
            if not matches: return self._send(400, {"error":"project_resolution_not_found","reason":f"找不到桌面項目：{query}"})
            if len(matches)>1: return self._send(400, {"error":"project_resolution_ambiguous","reason":f"匹配到多個桌面項目：{query}"})
            target={"type":"project","projectId":matches[0][0],"environment":{"type":"local"}}
        if target.get("type") == "project":
            if set(target) != {"type", "projectId", "environment"} or not isinstance(target["projectId"], str) or not target["projectId"] or target["environment"] != {"type": "local"}:
                raise ValueError("只支援明確項目 ID 的 local 桌面目標；不建分支")
        elif target.get("type") == "projectless":
            if set(target) != {"type", "directoryName"} or not isinstance(target["directoryName"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", target["directoryName"]):
                raise ValueError("projectless 需明確指定安全的單層 directoryName")
        else:
            raise ValueError("未知桌面目標；未建立")
        args = {key: data[key] for key in ("prompt", "title", "model", "thinking") if key in data}
        if not isinstance(args.get("prompt"), str) or not 1 <= len(args["prompt"]) <= 16000:
            raise ValueError("prompt 需為 1..16000 字")
        if ("model" in args and (not isinstance(args["model"], str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", args["model"]))) or ("thinking" in args and args["thinking"] not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}):
            raise ValueError("模型或推理等級無效；可省略以使用桌面預設")
        if "title" in args and (not isinstance(args["title"], str) or not 1 <= len(args["title"]) <= 200):
            raise ValueError("title 需為 1..200 字")
        args["target"] = target
        digest = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        with MUTATION_LOCK:
            directory = self.root / "desktop-created"
            path = directory / (request_id + ".json")
            if path.exists():
                record = json.loads(path.read_text(encoding="utf-8"))
                if record["request_hash"] != digest:
                    return self._send(409, {"error": "request_id 已用於不同內容；未建立"})
                return self._send(200 if record["state"] == "created" else 202, record)
            config = self.root / "desktop-tools.json"
            if not config.exists():
                return self._send(409, {"error": "未設定正式桌面工具入口；未建立"})
            server = json.loads(config.read_text(encoding="utf-8"))["server"]
            directory.mkdir(parents=True, exist_ok=True)
            record = {"request_id": request_id, "request_hash": digest, "state": "claimed_unknown",
                      "owner_input_verified": False, "permission_equivalence_verified": False}
            save(path, record)
        try:
            result = tool_json(server, "create_thread", args)
            # Preserve the official receipt. Creation is not proof of editable input or permissions.
            thread_id = result.get("threadId") if isinstance(result, dict) else None
            if not isinstance(thread_id, str) or not thread_id.strip():
                raise DesktopCreateError("missing_thread_id")
            record.update(state="created", receipt={"threadId": thread_id})
        except Exception as exc:
            record.update(state="creation_unknown", error_type=type(exc).__name__,
                          error_reason=str(exc) if isinstance(exc, DesktopCreateError)
                          else "create_thread_receipt_unverified")
        with MUTATION_LOCK:
            save(path, record)
        if record["state"] == "created":
            record_connection(self.root, "new")
        return self._send(200 if record["state"] == "created" else 202, record)

    def desktop_correction(self, data):
        # Reserve under the queue lock; never hold it during desktop IPC.
        from doorbell_desktop import correct_running_turn, correction_ack, record_connection
        cid, text = data.get("correction_id"), data.get("text")
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid):
            raise ValueError("correction_id 需為 1..80 個英數字、底線或連字號")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("矯正文字需為 1..4000 字")
        if data.get("risk") not in {"low", "high"}:
            raise ValueError("需明確指定 risk=low 或 high")
        if data["risk"] == "high" and data.get("owner_approved") is not True:
            return self._send(409, {"error": "高風險矯正需主人批准；未送出"})
        digest = hashlib.sha256(text.encode()).hexdigest()
        with MUTATION_LOCK:
            name = self.task(data, allow_pending=True)
            directory = self.root / "desktop-corrections" / name
            path = directory / (cid + ".json")
            record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
            if record and record["text_hash"] != digest:
                return self._send(409, {"error": "correction_id 已用於不同內容；未送出"})
            if not record:
                if (self.root / "local-done" / name).exists():
                    return self._send(409, {"error": "任務已結束；未送出"})
                journal = self.root / "local-pending" / name
                active = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else {}
                if active.get("status") != "running" or active.get("transport") != "native_queue":
                    return self._send(409, {"error": "只支援已綁定的桌面執行中回合；未送出"})
                if not active.get("thread_id") or not active.get("turn_id"):
                    return self._send(409, {"error": "缺少回合綁定；未送出"})
                config = self.root / "desktop-tools.json"
                if not config.exists():
                    return self._send(409, {"error": "未設定正式桌面工具入口；未送出"})
                server = json.loads(config.read_text(encoding="utf-8"))["server"]
                directory.mkdir(parents=True, exist_ok=True)
                if len(list(directory.glob("*.json"))) >= 3:
                    return self._send(409, {"error": "同任務最多三次矯正；未送出"})
                record = {"task_id": name, "correction_id": cid, "text_hash": digest,
                          "thread_id": active["thread_id"], "turn_id": active["turn_id"],
                          "server": server, "state": "claimed_unknown", "model_ack": False}
                save(path, record)  # Persist before IPC; crashes never cause replay.
                fresh = True
            else:
                fresh = False
        if fresh:
            try:
                result = correct_running_turn(record["server"], record["thread_id"],
                         record["turn_id"], cid, text)
            except Exception:
                result = {"state": "delivery_unknown", "model_ack": False}
            with MUTATION_LOCK:
                record.update(result)
                save(path, record)
                if result.get("receipt_turn_id"):
                    record_connection(self.root, "correction")
                append_event(self.root, name, "correction/receipt", {
                    "correction_id": cid, "state": record["state"], "model_ack": False})
        if record["state"] in {"sent_unconfirmed", "different_turn_unconfirmed"}:
            receipt_turn = record.get("receipt_turn_id") or (record["turn_id"] if record.get("same_turn") is True else None)
            try:
                ack = receipt_turn is not None and correction_ack(record["server"], record["thread_id"], receipt_turn, cid)
            except Exception:
                ack = False
            if ack:
                with MUTATION_LOCK:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    already_acknowledged = record.get("model_ack", False)
                    record.update(state="acknowledged" if record.get("same_turn") else
                                  "different_turn_acknowledged", model_ack=True, ack_turn_id=receipt_turn)
                    save(path, record)
                    if not already_acknowledged:
                        append_event(self.root, name, "correction/ack", {"correction_id": cid,
                                 "turn_id": receipt_turn, "same_turn": record.get("same_turn"), "model_ack": True})
        code = 200 if record.get("model_ack") else 409 if record["state"] == "not_sent" else 202
        return self._send(code, {k: v for k, v in record.items() if k not in {"server", "text_hash"}})

    def mutate(self, endpoint, data):
        if endpoint == "/context/settings":
            from doorbell_context import configure
            return self._send(200, configure(self.root, data))
        if endpoint == "/context/calibrate":
            from doorbell_context import calibrate
            if "thread_id" not in data or "count" not in data:
                raise ValueError("thread_id 與 count 必填")
            return self._send(200, calibrate(self.root, data["thread_id"], data["count"]))
        if endpoint == "/task/progress":
            from doorbell_reports import Conflict, accept, public
            try:
                report = accept(self.root, data,
                                lambda task, kind, value: append_event(self.root, task, kind, value))
            except Conflict:
                return self._send(409, {"error": "任務綁定無效或已結束"})
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, RuntimeError):
                return self._send(503, {"error": "進度儲存暫不可用；結果未知"})
            except ValueError:
                return self._send(400, {"error": "進度請求格式無效"})
            return self._send(202, {"ok": True, "report": public(report)})
        if endpoint == "/adopt/register":
            project = data.get("project")
            if data.get("confirmed") is not True or not isinstance(project, str) or not project.strip():
                raise ValueError("需要項目名與主人明確確認")
            thread = resolve_thread(data.get("thread"), self.workspace)
            cwd = thread["cwd"]
            if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
                raise ValueError("Codex 未提供可用的本機工作區；未註冊")
            if cwd != data.get("workspace"):
                return self._send(409, {"error": "工作區不符；請重新解析"})
            path = self.root / "adopted-projects.json"
            bindings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            target = {"project": project, "workspace": cwd, "thread_id": thread["id"]}
            if project in bindings and bindings[project] != target:
                return self._send(409, {"error": "接管名稱已有不同綁定；不覆蓋"})
            if project not in bindings:
                save(path, {**bindings, project: target})
            return self._send(200, {"target": target})
        if endpoint == "/task":
            if "adopted_project" in data:
                alias = data["adopted_project"]
                if not isinstance(alias, str) or any(k in data for k in
                        ("project", "workspace", "thread_id", "mode", "desktop_only", "section_id")):
                    raise ValueError("接管派單不可另外指定目標")
                path = self.root / "adopted-projects.json"
                bindings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                if alias not in bindings:
                    raise FileNotFoundError("找不到已確認的接管項目")
                data = {**data, **bindings[alias], "mode": "existing", "desktop_only": True}
            if (self.root / "STOP").exists():
                return self._send(409, {"error": "常駐已停止；請從安裝器重新啟動"})
            if data.get("mode") == "new":
                return self._send(409, {"error": "橋開新聊天會鎖住桌面；請先在桌面開聊天，再用接管或桌面持有模式派單"})
            validate(data, self.workspace)
            timeout = data.get("timeout", 1800)
            if type(timeout) not in (int, float) or not 1 <= timeout <= 7200:
                raise ValueError("timeout 必須是 1..7200 秒")
            key = self.headers.get("Idempotency-Key")
            if key and not 1 <= len(key) <= 256:
                raise ValueError("Idempotency-Key 長度須 1..256")
            name = hashlib.sha256(key.encode()).hexdigest() + ".json" if key else f"{time.time_ns()}-{uuid.uuid4().hex}.json"
            for directory in ("local-queue", "local-done"):
                existing = self.root / directory / name
                if existing.exists():
                    stored = json.loads(existing.read_text(encoding="utf-8"))
                    original = stored.get("request", stored)
                    original = {k: v for k, v in original.items() if k != "accepted_at"}
                    if original != data:
                        return self._send(409, {"error": "同一 Idempotency-Key 不能提交不同任務"})
                    return self._send(200, {"ok": True, "queued": name, "duplicate": True})
            if (self.root / "local-pending" / name).exists():
                return self._send(409, {"error": "此任務已有執行紀錄但缺少佇列或結果；先對帳，不重新受理"})
            directory = self.root / "local-queue"
            directory.mkdir(exist_ok=True)
            same_project = []
            for queued_path in directory.glob("*.json"):
                try:
                    queued = json.loads(queued_path.read_text(encoding="utf-8"))
                    if queued.get("project") == data.get("project") and queued.get("workspace") == data.get("workspace"):
                        same_project.append({"task_id": queued_path.name, "title": queued.get("title") or "未命名任務"})
                except (OSError, ValueError):
                    continue
            save(directory / name, {**data, "accepted_at": now()})
            append_event(self.root, name, "task/queued", {"project": data.get("project", self.workspace)})
            wake = getattr(self.server, "scheduler_wakeup", None)
            if wake is not None:
                wake.set()
            return self._send(200, {"ok": True, "queued": name, **({"merge_hint": {"message": "同項目已有排隊單，可合併補充或取消後重派", "tasks": same_project}} if same_project else {})})
        if endpoint in {"/cancel", "/merge", "/steer", "/priority", "/retry", "/reconcile"}:
            name = self.task(data, allow_pending=endpoint == "/reconcile")
            completed = self.root / "local-done" / name
            if endpoint != "/retry" and completed.exists():
                return self._send(409, {"error": "任務已結束；不會重播"})
            if endpoint == "/cancel":
                directory = self.root / "local-cancel"
                directory.mkdir(exist_ok=True)
                save(directory / name, {"time": now()})
            elif endpoint == "/merge":
                # mutate() and scheduler's final read/claim share MUTATION_LOCK.
                if (self.root / "local-pending" / name).exists():
                    return self._send(409, {"error": "任務已領取；未合併，請勿當成已送入回合"})
                if (self.root / "local-cancel" / name).exists():
                    return self._send(409, {"error": "任務已請求取消；未合併"})
                text, request_id = data.get("text"), data.get("request_id")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("補充文字不能空白")
                if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
                    raise ValueError("request_id 必須是 1..128 字元的唯一補充識別碼")
                path = self.root / "local-queue" / name
                task = json.loads(path.read_text(encoding="utf-8"))
                additions = task.get("merge_requests", {})
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if request_id in additions:
                    if additions[request_id] != digest:
                        return self._send(409, {"error": "request_id 已用於不同補充；未合併"})
                    return self._send(200, {"ok": True, "task_id": name, "merged": True, "duplicate": True})
                task["spec"] += "\n\n" + text
                task["merge_requests"] = {**additions, request_id: digest}
                validate(task, self.workspace)
                save(path, task)
                append_event(self.root, name, "task/merged", {"request_id": request_id})
                return self._send(200, {"ok": True, "task_id": name, "merged": True})
            elif endpoint == "/steer":
                journal = self.root / "local-pending" / name
                active = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else {}
                if active.get("status") != "running":
                    return self._send(409, {"error": "只有執行中的任務可以介入"})
                if active.get("transport") == "native_queue":
                    return self._send(409, {"error": "桌面原生回合沒有跨程序 steer 回執；未送出，請在桌面直接輸入"})
                if not isinstance(data.get("text"), str) or not data["text"].strip():
                    raise ValueError("介入文字不能空白")
                directory = self.root / "controls" / name
                directory.mkdir(parents=True, exist_ok=True)
                control_id = str(time.time_ns())
                save(directory / (control_id + ".json"), {"id": control_id, "action": "steer", "text": data["text"]})
            elif endpoint == "/priority":
                if (self.root / "local-pending" / name).exists():
                    return self._send(409, {"error": "已執行的任務不能重新排序；可取消或介入"})
                path = self.root / "local-queue" / name
                task = json.loads(path.read_text(encoding="utf-8"))
                task["priority"] = data.get("priority", 100)
                validate(task, self.workspace)
                save(path, task)
            elif endpoint == "/reconcile":
                # Owner explicitly confirms orphaned work is no longer executing.
                if data.get("effects_reviewed") is not True:
                    raise ValueError("需明確確認 effects_reviewed=true；未知效果不自動重試")
                if not (self.root / "PAUSE").exists():
                    return self._send(409, {"error": "先暫停隊列，再確認孤兒任務"})
                journal = self.root / "local-pending" / name
                record = json.loads(journal.read_text(encoding="utf-8"))
                if getattr(self.server, "active_scheduler", False):
                    return self._send(409, {"error": "工作仍在本服務執行，不可強行解除"})
                if record.get("status") != "running":
                    return self._send(409, {"error": "不是待核對的孤兒執行紀錄；未改寫"})
                completed.parent.mkdir(exist_ok=True)
                save(completed, {**record, "status": "reviewed", "effects_unknown": True, "completed_at": now(),
                                 "report": "主人已檢查效果；未自動重試"})
                save(journal, {**record, "status": "reviewed"})
            elif endpoint == "/retry":
                if not completed.exists() or data.get("effects_reviewed") is not True:
                    return self._send(409, {"error": "重試前須完成任務並明確確認 effects_reviewed=true"})
                old = json.loads(completed.read_text(encoding="utf-8"))
                original = old.get("request")
                if not original:
                    return self._send(409, {"error": "舊版結果未保留任務；請手動重新提交，不會猜測指令"})
                retry_name = hashlib.sha256(("retry:" + name).encode()).hexdigest() + ".json"
                for directory in ("local-queue", "local-done"):
                    if (self.root / directory / retry_name).exists():
                        return self._send(200, {"ok": True, "queued": retry_name, "duplicate": True})
                if (self.root / "local-pending" / retry_name).exists():
                    return self._send(409, {"error": "補送已有執行紀錄；先對帳，不再建同一筆"})
                task = {**original, "mode": "continue", "retry_of": name, "accepted_at": now()}
                if old.get("thread_id"):
                    task["thread_id"] = old["thread_id"]
                directory = self.root / "local-queue"
                directory.mkdir(exist_ok=True)
                save(directory / retry_name, task)
                append_event(self.root, retry_name, "task/retry", {"retry_of": name})
                return self._send(200, {"ok": True, "queued": retry_name})
            append_event(self.root, name, endpoint[1:], {"accepted": True})
            return self._send(202, {"ok": True, "task_id": name,
                                    **({"cancel_requested": True, "terminal": False} if endpoint == "/cancel" else {})})
        if endpoint in {"/pause", "/resume", "/stop"}:
            if endpoint == "/stop" and data.get("idle_only") is True:
                queued = any((self.root / "local-queue").glob("*.json"))
                unfinished = any(not (self.root / "local-done" / path.name).exists()
                                 for path in (self.root / "local-pending").glob("*.json"))
                if queued or unfinished:
                    return self._send(409, {"error": "有未結任務；未停止常駐"})
            if endpoint == "/resume":
                if (self.root / "PAUSE").exists():
                    (self.root / "PAUSE").unlink()
                wake = getattr(self.server, "scheduler_wakeup", None)
                if wake is not None:
                    wake.set()
            else:
                save(self.root / "PAUSE", {"time": now()})
                if endpoint == "/stop":
                    save(self.root / "STOP", {"time": now()})
                if data.get("cancel_running") is True or endpoint == "/stop":
                    directory = self.root / "local-cancel"
                    directory.mkdir(exist_ok=True)
                    for path in (self.root / "local-pending").glob("*.json"):
                        save(directory / path.name, {"time": now()})
            append_event(self.root, None, endpoint[1:], {"cancel_running": data.get("cancel_running", False)})
            return self._send(202, {"ok": True})
        if endpoint == "/workspace":
            parent = Path(data.get("parent", ""))
            name = data.get("name", "")
            if not parent.is_absolute() or not parent.is_dir() or not isinstance(name, str) or not name or any(c in name for c in '/\\:') or name in {".", ".."}:
                raise ValueError("需存在的絕對 parent 與單層 name")
            target = parent / name
            if target.exists():
                raise ValueError("目的地已存在，不會覆寫")
            kind = data.get("kind", "folder")
            if kind == "folder":
                target.mkdir()
            elif kind == "worktree":
                repository = Path(data.get("repository", ""))
                branch = data.get("branch", "codex/" + name)
                if not repository.is_absolute() or not repository.is_dir() or not isinstance(branch, str) or branch.startswith("-"):
                    raise ValueError("worktree 需要 repository 絕對路徑與有效分支")
                result = subprocess.run(["git", "-C", str(repository), "worktree", "add", "-b", branch, str(target)],
                                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                if result.returncode:
                    raise RuntimeError(result.stderr.strip())
            else:
                raise ValueError("kind 須為 folder 或 worktree")
            append_event(self.root, None, "workspace/created", {"path": str(target), "kind": kind})
            return self._send(201, {"workspace": str(target), "rollback": "目錄與 worktree 保留；請檢查後手動移除"})
        self._send(404, {"error": "找不到端點"})


def alert_unstarted_tasks(root, *, clock=None):
    """One durable attention event per task after 60s without a model turn."""
    from datetime import datetime, timezone
    clock = time.time() if clock is None else clock
    for path in (root / "local-queue").glob("*.json"):
        if (root / "local-done" / path.name).exists():
            continue
        task = json.loads(path.read_text(encoding="utf-8"))
        pending = root / "local-pending" / path.name
        journal = json.loads(pending.read_text(encoding="utf-8")) if pending.exists() else {}
        if journal.get("turn_id"):
            continue
        accepted = task.get("accepted_at")
        since = datetime.fromisoformat(accepted).timestamp() if accepted else path.stat().st_mtime
        if clock - since < 60:
            continue
        directory = root / "scheduler-alerts"
        directory.mkdir(exist_ok=True)
        receipt = directory / path.name
        if receipt.exists():
            continue
        value = {"status": "unknown", "needs_attention": True,
                 "message": "任務入佇列超過60秒，尚未確認模型回合開始；請查排隊原因。",
                 "wait_seconds": int(clock - since), "stage": journal.get("stage", "queued"),
                 "created_at": datetime.fromtimestamp(clock, timezone.utc).isoformat()}
        append_event(root, path.name, "scheduler/start_delayed", value)
        save(receipt, value)


def recover_terminal_reports(root, inspect, *, mutation_lock=MUTATION_LOCK):
    """Read metadata pages, then only the exact bridge-owned turn's full items."""
    recovered = 0
    for path in (root / "local-done").glob("*.json"):
        before = json.loads(path.read_text(encoding="utf-8"))
        if before.get("reason") == "native_report_recovered" and not before.get("recovery_event_id"):
            with mutation_lock:
                event_id = append_event(root, path.name, "task/report_recovered", {
                    "status": before["status"], "result_id": path.name, "needs_attention": True,
                    "report_sha256": hashlib.sha256(before["report"].encode()).hexdigest(),
                    "recovered_at": now()}, return_event_id=True)
                save(path, {**before, "recovery_event_id": event_id})
            continue
        if before.get("status") != "attention" or not before.get("turn_id") or not before.get("thread_id"):
            continue
        cursor = None
        turn = None
        # Bounded metadata-only scan; no unrelated turn transcript is loaded.
        for _ in range(100):
            params = {"threadId": before["thread_id"], "limit": 1,
                      "itemsView": "notLoaded", "sortDirection": "desc", "cursor": cursor}
            response = inspect("thread/turns/list", params, before["workspace"])
            rows = response.get("data", [])
            if rows and rows[0].get("id") == before["turn_id"]:
                if rows[0].get("completedAt") is None or rows[0].get("status") not in {
                        "completed", "failed", "interrupted"}:
                    break
                full = inspect("thread/turns/list", {**params, "itemsView": "full"}, before["workspace"])
                values = full.get("data", [])
                if len(values) == 1 and values[0].get("id") == before["turn_id"]:
                    turn = values[0]
                break
            following = response.get("nextCursor")
            if not following or following == cursor:
                break
            cursor = following
        if not turn or turn.get("completedAt") is None or turn.get("status") not in {
                "completed", "failed", "interrupted"}:
            continue
        messages = [i.get("text", "") for i in turn.get("items", []) if i.get("type") == "agentMessage"]
        report = "\n".join(messages).strip()
        # An empty successful turn is not proof that its final report was recovered.
        if not report:
            continue
        status = {"completed": "done", "failed": "failed", "interrupted": "cancelled"}[turn["status"]]
        with mutation_lock:
            current = json.loads(path.read_text(encoding="utf-8"))
            if current != before:
                continue
            proof = {"turn_id": turn["id"], "turn_status": turn["status"],
                     "completed_at": turn["completedAt"], "checked_at": now(),
                     "source": "thread/turns/list exact full turn"}
            save(path, {**current, "status": status, "report": report,
                        "reason": "native_report_recovered", "effects_unknown": False,
                        "effects_running": False, "turn_status": turn["status"],
                        "exit_code": 0 if status == "done" else 1,
                        "terminal_reconciliation": proof})
            with path.open("r+b") as stream:
                os.fsync(stream.fileno())
            pending = root / "local-pending" / path.name
            if pending.exists():
                journal = json.loads(pending.read_text(encoding="utf-8"))
                if journal.get("turn_id") == turn["id"]:
                    save(pending, {**journal, "status": status, "effects_unknown": False,
                                   "effects_running": False, "terminal_reconciliation": proof})
            # task/completed is immutable and may already be attention: issue a
            # separate durable recovery event pointing to the complete result.
            event_id = append_event(root, path.name, "task/report_recovered", {
                "status": status, "result_id": path.name, "needs_attention": True,
                "report_sha256": hashlib.sha256(report.encode()).hexdigest(),
                "recovered_at": now()}, return_event_id=True)
            restored = json.loads(path.read_text(encoding="utf-8"))
            save(path, {**restored, "recovery_event_id": event_id})
            recovered += 1
    return recovered


def reconcile_finished_submissions(root, inspect, *, mutation_lock=MUTATION_LOCK):
    """Release only exact native turns with a durable completion time; never enqueue."""
    registry = root / "appserver-projects.json"
    if not registry.exists():
        return 0
    with mutation_lock:
        projects = json.loads(registry.read_text(encoding="utf-8"))
    released = 0
    for project, record in projects.items():
        receipt = record.get("native_submission") or {}
        if receipt.get("state") != "attention" or not receipt.get("turn_id"):
            continue
        name = receipt.get("submission_id", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.json", name):
            continue
        # Only reconcile an archived uncertain execution, not a live worker.
        result_path = root / "local-done" / name
        if not result_path.exists():
            continue
        try:
            response = inspect("thread/turns/list", {
                "threadId": receipt["thread_id"], "limit": 100,
                "itemsView": "summary", "sortDirection": "desc"}, record["workspace"])
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            append_event(root, name, "task/reconciliation_unavailable", {
                "reason": type(exc).__name__, "effects_unknown": True})
            continue
        turn = next((t for t in response.get("data", [])
                     if t.get("id") == receipt["turn_id"]), None)
        if not turn or turn.get("completedAt") is None or turn.get("status") not in {
                "completed", "failed", "interrupted"}:
            continue
        with mutation_lock:
            current = json.loads(registry.read_text(encoding="utf-8"))
            live = current.get(project, {}).get("native_submission")
            if live != receipt:
                continue
            proof = {"turn_id": turn["id"], "turn_status": turn["status"],
                     "completed_at": turn["completedAt"], "checked_at": now(),
                     "source": "thread/turns/list"}
            # Preserve the original report/status: metadata is not a recovered report.
            for path in (root / "local-pending" / name, result_path):
                if path.exists():
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if value.get("turn_id") not in (None, turn["id"]):
                        raise ValueError("native reconciliation identity mismatch")
                    save(path, {**value, "effects_unknown": False, "effects_running": False,
                                "terminal_reconciliation": proof})
            live.update(state=turn["status"], terminal_reconciliation=proof)
            save(registry, current)
            append_event(root, name, "task/reconciled", proof)
            released += 1
    return released


def validate_host(host):
    try:
        address = ipaddress.IPv4Address(host)
    except (ipaddress.AddressValueError, TypeError):
        raise ValueError("監聽地址只能是 127.0.0.1 或明確的 Tailscale IPv4") from None
    if str(address) != "127.0.0.1" and address not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise ValueError("拒絕公網、全網卡或一般區域網路監聽；只允許 loopback / Tailscale IPv4")
    return str(address)


SCHEDULER_STALL_SECONDS = 30


def scheduler_health(started, last_scan, error, alive, clock):
    last_clock, last_time = last_scan if last_scan is not None else (started, None)
    if not alive:
        state = "stopped"
    elif clock - last_clock >= SCHEDULER_STALL_SECONDS:
        state = "stalled"
    elif error:
        state = "degraded"
    else:
        state = "scanning" if last_scan is not None else "starting"
    return {"scheduler_state": state, "scheduler_last_scan_at": last_time,
            "scheduler_last_error": error}


def serve(state_dir, workspace, verifier, port=PORT, once=False, host="127.0.0.1", verifier_path=None, console_port=None):
    state_dir.mkdir(parents=True, exist_ok=True)
    with claim(state_dir / "listener.lock"):
        return _serve(state_dir, workspace, verifier, port, once, host, verifier_path, console_port)


def _serve(state_dir, workspace, verifier, port=PORT, once=False, host="127.0.0.1", verifier_path=None, console_port=None):
    host = validate_host(host)
    from doorbell_scheduler import drain
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "bridge-state.json"
    state = {"workspace": str(Path(workspace).resolve()), "local_bridge": True}
    if not path.exists():
        save(path, state)
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.state_dir, server.workspace, server.auth_verifier = state_dir, state["workspace"], verifier
    server.verifier_path = verifier_path
    server.bridge_address = f"http://{host}:{port}"
    server.active_scheduler = False
    server.scheduler_wakeup = threading.Event()
    stopping = threading.Event()
    scheduler_started = time.monotonic()
    last_scan = scheduler_error = None

    def scanned():
        nonlocal last_scan, scheduler_error
        last_scan = (time.monotonic(), now())
        scheduler_error = None

    def heartbeat():
        next_tick = 0
        error_reported = False
        while not stopping.is_set():
            try:
                save(state_dir / "heartbeat.json", {"time": now(), "pid": os.getpid(),
                                                   "active_scheduler": server.active_scheduler,
                                                   "scheduler_alive": scheduler.is_alive(),
                                                   **scheduler_health(scheduler_started, last_scan, scheduler_error,
                                                                      scheduler.is_alive(), time.monotonic())})
                if time.monotonic() >= next_tick:
                    from doorbell_reports import tick
                    with MUTATION_LOCK:
                        alert_unstarted_tasks(state_dir)
                        tick(state_dir, lambda task, kind, value:
                             append_event(state_dir, task, kind, value))
                    error_reported = False
            except Exception:
                next_tick = time.monotonic() + 30
                if not error_reported:
                    error_reported = True
                    error = {"status": "unknown", "message": "進度監測暫不可用；需要獨立查證。",
                             "needs_attention": True, "untrusted": True,
                             "requires_independent_evidence": True}
                    try:
                        with MUTATION_LOCK:
                            save(state_dir / "reporting-error.json", error)
                            append_event(state_dir, None, "reporting/error", error)
                    except Exception:
                        print("reporting/error: local persistence unavailable", flush=True)
            stopping.wait(2)
    def worker():
        nonlocal scheduler_error
        try:
            with claim(state_dir / "queue.lock"):
                while not stopping.is_set() and not (state_dir / "STOP").exists():
                    try:
                        server.active_scheduler = True
                        reconcile_finished_submissions(state_dir, inspect_codex)
                        drain(state, path, mutation_lock=MUTATION_LOCK, on_scan=scanned)
                    except Exception as exc:
                        scheduler_error = type(exc).__name__
                        append_event(state_dir, None, "scheduler/error", {"error": f"{type(exc).__name__}: {exc}"})
                    finally:
                        server.active_scheduler = False
                    if once:
                        break
                    server.scheduler_wakeup.wait(2)
                    server.scheduler_wakeup.clear()
        except RuntimeError as exc:
            append_event(state_dir, None, "scheduler/error", {"error": str(exc)})
        finally:
            stopping.set()
            server.shutdown()
    def recovery():
        while not stopping.is_set():
            try:
                recover_terminal_reports(state_dir, inspect_codex)
            except (OSError, RuntimeError, ValueError, TimeoutError, KeyError) as exc:
                append_event(state_dir, None, "report/recovery_unavailable", {
                    "reason": type(exc).__name__, "needs_attention": True})
            stopping.wait(30)
    scheduler = threading.Thread(target=worker, daemon=True)
    scheduler.start()
    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=recovery, daemon=True).start()
    local_console = None
    if console_port is not None or host != "127.0.0.1":
        try:
            local_console = ThreadingHTTPServer(("127.0.0.1", console_port or 18766), Handler)
            local_console.daemon_threads = True
            local_console.local_console_trust = True
            for attr in ("state_dir", "workspace", "auth_verifier", "verifier_path", "scheduler_wakeup", "bridge_address"):
                setattr(local_console, attr, getattr(server, attr))
            threading.Thread(target=local_console.serve_forever, daemon=True).start()
        except OSError:
            append_event(state_dir, None, "console/loopback_unavailable", {"needs_attention": True})
    try:
        server.serve_forever(poll_interval=.25)
    finally:
        stopping.set()
        if local_console is not None:
            local_console.shutdown()
            local_console.server_close()
        scheduler.join(timeout=20)
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=STATE)
    parser.add_argument("--workspace", default=CWD)
    parser.add_argument("--auth-verifier-file", required=True, type=Path,
                        help="SHA-256 verifier file reference; never pass a plaintext key")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--console-port", type=int, choices=range(1024,65536), metavar="1024..65535")
    parser.add_argument("--host", default="127.0.0.1", help="Exact loopback or Tailscale IPv4; never wildcard/public")
    args = parser.parse_args()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock = args.state_dir / "listener.lock"
    if lock.exists():
        try: lock.unlink()
        except OSError: pass
    with (args.state_dir / "resident.log").open("a", encoding="utf-8", buffering=1) as log:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            try:
                try:
                    load_auth_verifiers(args.auth_verifier_file)
                except ValueError:
                    parser.error("驗證器配置不可用")
                if not Path(args.workspace).is_dir() or not 1 <= args.port <= 65535:
                    parser.error("workspace 或 port 無效")
                serve(args.state_dir.resolve(), args.workspace, None, args.port, host=args.host,
                      verifier_path=args.auth_verifier_file.resolve(), console_port=args.console_port)
            except Exception:
                traceback.print_exc()
                raise SystemExit(1)


if __name__ == "__main__":
    main()


