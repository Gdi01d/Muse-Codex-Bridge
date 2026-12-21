"""Reusable bounded UTF-8 app-server stdio transport (stdlib only)."""
import json
import os
import queue
import subprocess
import threading
import time

CWD = r"D:\Orca\orca-codex-sample"


class Client:
    def __init__(self, command, timeout, cwd=CWD):
        self.deadline = time.monotonic() + timeout
        self.events = queue.Queue()
        self.pending = []
        self.sequence = 0
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        text=True, encoding="utf-8", cwd=cwd,
                                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            try:
                self.events.put(json.loads(line))
            except json.JSONDecodeError:
                self.events.put(RuntimeError("Invalid JSON from app-server"))
                return
        self.events.put(RuntimeError("app-server closed stdout"))

    def send(self, value):
        self.process.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def receive(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Probe deadline exceeded")
        try:
            message = self.events.get(timeout=remaining)
        except queue.Empty:
            raise TimeoutError("Probe deadline exceeded") from None
        if isinstance(message, Exception):
            raise message
        # Never approve tools, permissions, or interactive requests.
        if "method" in message and "id" in message:
            self.send({"id": message["id"], "error": {
                "code": -32601, "message": "Doorbell does not handle interactive requests"}})
        return message

    def request(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        self.send({"id": identifier, "method": method, "params": params})
        while True:
            message = self.receive()
            if message.get("id") == identifier and "method" not in message:
                if "error" in message:
                    # Do not echo arbitrary server errors (could contain private config).
                    raise RuntimeError("RPC failed: " + method)
                return message["result"]
            self.pending.append(message)

    def notification(self):
        return self.pending.pop(0) if self.pending else self.receive()

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                # codex.cmd wraps child processes: killing only cmd leaks the writer.
                subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
            else:
                self.process.kill()
            self.process.wait(timeout=3)
        self.process.stdout.close()



def dispatch(client, workspace, project, prompt, record, persist, strict=False, effort="low"):
    """Persist thread identity before sending a turn; never retry unknown work."""
    client.request("initialize", {"clientInfo": {
        "name": "chiefcat_doorbell", "version": "2.0.0"}})
    client.send({"method": "initialized", "params": {}})
    resumed = False
    if record.get("thread_id"):
        try:
            params = {"threadId": record["thread_id"], "model": "gpt-6.2-sol",
                      "sandbox": "danger-full-access", "approvalPolicy": "never"}
            if not strict:
                params["cwd"] = workspace
            client.request("thread/resume", params)
            resumed = True
        except Exception:
            # Never open a new chat for an existing project: cache loss.
            raise
    if not resumed:
        record["status"] = "creating"
        persist()
        response = client.request("thread/start", {"cwd": workspace,
                                  "model": "gpt-6.2-sol", "ephemeral": False,
                                  "sandbox": "danger-full-access",
                                  "approvalPolicy": "never",
                                  "config": {"model_reasoning_effort": effort}})
        record["thread_id"] = response["thread"]["id"]
        record["status"] = "ready"
        persist()
    thread_id = record["thread_id"]
    if not strict:
        client.request("thread/name/set", {"threadId": thread_id,
                       "name": "[ChiefCat] " + project})
    response = client.request("turn/start", {"threadId": thread_id,
                              "model": "gpt-6.2-sol", "effort": effort,
                              "input": [{"type": "text", "text": prompt}]})
    turn_id = response["turn"]["id"]
    record["turn_id"] = turn_id
    persist()
    messages = []
    while True:
        event = client.notification()
        params = event.get("params", {})
        if params.get("threadId") != thread_id:
            continue
        if params.get("turnId", turn_id) != turn_id:
            continue
        if event.get("method") == "item/completed":
            item = params["item"]
            if item.get("type") == "agentMessage" and item.get("text", "").strip():
                messages.append(item["text"])
        if event.get("method") == "turn/completed" and params["turn"]["id"] == turn_id:
            status = params["turn"]["status"]
            break
    listed = False
    cursor = None
    while True:
        page = client.request("thread/list", {"cwd": workspace, "limit": 100,
                              "cursor": cursor,
                              "sourceKinds": ["cli", "vscode", "exec", "appServer", "unknown"]})
        if any(t["id"] == thread_id for t in page["data"]):
            listed = True
            break
        cursor = page.get("nextCursor")
        if not cursor:
            break
    return {"thread_id": thread_id, "turn_id": turn_id, "turn_status": status,
            "listed": listed, "report": "\n".join(messages),
            "exit_code": 0 if status == "completed" and messages and listed else 1}
