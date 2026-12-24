# muse-codex-bridge | Author: Gdi01d
"""Bounded UTF-8 app-server stdio transport."""
from collections import deque
from pathlib import Path
import json
import hashlib
import os
import queue
import subprocess
import threading
import time
import uuid
import re

CWD = str(Path.cwd())
MODEL = "gpt-6.2-sol"


class CancelledError(RuntimeError):
    pass


class RPCError(RuntimeError):
    def __init__(self, method, error):
        self.method = method
        self.code = error.get("code")
        self.error = error
        super().__init__(f"{method} [{self.code}]: {error.get('message', '')}")


def failure_class(error):
    """Classify server-owned structured evidence, never task text or exception prose."""
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if isinstance(info, str):
        if info == "usageLimitExceeded":
            return "quota"
        if info in {"unauthorized", "badRequest", "sandboxError"}:
            return "auth_or_config"
        if info in {"rateLimitExceeded", "serverOverloaded", "internalServerError", "flexUnavailable"}:
            return "service_transient"
        if info in {"contextWindowExceeded", "sessionBudgetExceeded"}:
            return "task_needs_review"
    if isinstance(info, dict) and len(info) == 1:
        kind, detail = next(iter(info.items()))
        if kind in {"httpConnectionFailed", "responseStreamConnectionFailed",
                    "responseStreamDisconnected", "responseTooManyFailedAttempts"} and isinstance(detail, dict):
            status = detail.get("httpStatusCode")
            if status in (401, 403):
                return "auth_or_config"
            if status is None or status in (408, 429, 500, 502, 503, 504):
                return "service_transient"
    return "unknown"


def progress_fields(text):
    match = re.fullmatch(r"MUSE_PROGRESS ([1-9][0-9]{0,5}) "
                         r"(progress|blocked|decision|deviation) "
                         r"(milestone|finding|blocker|next)", text.strip())
    if match:
        seq, status, topic = match.groups()
        return {"seq": int(seq), "status": status, "topic": topic}
    match = re.fullmatch(r"第([1-9][0-9]{0,5})次(進度|卡住|待決策|偏航提醒)[：:]([^\r\n]{1,200})", text.strip())
    if match and match[3].strip():
        status, topic = {"進度": ("progress", "milestone"), "卡住": ("blocked", "blocker"),
                         "待決策": ("decision", "next"), "偏航提醒": ("deviation", "finding")}[match[2]]
        return {"seq": int(match[1]), "status": status, "topic": topic}
    return None


class Client:
    def __init__(self, command, timeout, cwd=CWD):
        self.deadline = time.monotonic() + timeout
        self.events = queue.Queue()
        self.pending = []
        self.sequence = 0
        self.cancel_check = None
        self.stderr = deque(maxlen=5)
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", cwd=cwd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.stdout_reader = threading.Thread(target=self._read, daemon=True)
        self.stdout_reader.start()
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.stderr_reader.start()

    def _read_stderr(self):
        try:
            for line in self.process.stderr:
                self.stderr.append(line.strip()[:500])
        finally:
            self.process.stderr.close()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    self.events.put(json.loads(line))
                except json.JSONDecodeError:
                    self.events.put(RuntimeError("app-server 輸出不是合法 JSON"))
                    return
            self.events.put(EOFError("app-server 已關閉輸出"))
        finally:
            self.process.stdout.close()

    def send(self, value):
        self.process.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def receive(self, until=None):
        deadline = self.deadline if until is None else min(self.deadline, until)
        while True:
            check = getattr(self, "cancel_check", None)
            if check and check():
                raise CancelledError("收到取消要求")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待 app-server 逾時")
            try:
                message = self.events.get(timeout=min(.25, remaining))
                break
            except queue.Empty:
                continue
        if isinstance(message, EOFError):
            self.stderr_reader.join(.25)
            details = " | ".join(tuple(self.stderr))
            raise RuntimeError(f"{message}: {details}") from None
        if isinstance(message, Exception):
            raise message
        if "method" in message and "id" in message:
            self.send({"id": message["id"], "error": {
                "code": -32601, "message": "Bridge does not handle interactive requests"}})
        return message

    def request(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        self.send({"id": identifier, "method": method, "params": params})
        while True:
            message = self.receive()
            if message.get("id") == identifier and "method" not in message:
                if "error" in message:
                    raise RPCError(method, message["error"])
                return message["result"]
            self.pending.append(message)

    def notification(self, timeout=None):
        if self.pending:
            return self.pending.pop(0)
        return self.receive() if timeout is None else self.receive(time.monotonic() + timeout)

    def close(self):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
            else:
                self.process.kill()
            self.process.wait(timeout=3)
        # A Windows launcher descendant can inherit an output handle even after
        # the tracked child exits. Closing a TextIOWrapper from this thread can
        # then wait forever on the reader's lock. Each reader owns/closes its
        # stream; bounded joins must not stall queue cancellation or writer retry.
        self.stdout_reader.join(timeout=1)
        self.stderr_reader.join(timeout=1)
        self.output_cleanup_pending = self.stdout_reader.is_alive() or self.stderr_reader.is_alive()


def initialize(client, *, experimental=False):
    params = {"clientInfo": {"name": "muse_bridge", "version": "1.0.0"}}
    if experimental:
        params["capabilities"] = {"experimentalApi": True}
    client.request("initialize", params)
    client.send({"method": "initialized", "params": {}})


def pages(client, method, **params):
    cursor = None
    while True:
        page = client.request(method, {**params, "cursor": cursor})
        yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return


def group(client, project, record, persist):
    if not record.get("section_id"):
        matches = [s["id"] for s in pages(client, "threadSection/list", limit=100)
                   if s["name"] == project]
        if len(matches) > 1:
            raise ValueError("有多個同名會話區段，請明確指定 section_id")
        record["section_id"] = matches[0] if matches else client.request(
            "threadSection/create", {"name": project})["section"]["id"]
        persist()
    client.request("thread/section/move", {"threadId": record["thread_id"],
                                           "sectionId": record["section_id"]})



def native_project(client, workspace, name, record, persist):
    """Use the installed native project API, not thread sections as membership."""
    root = str(Path(workspace).resolve())
    def owns_workspace(project):
        return any(os.path.normcase(str(Path(item["path"]).resolve())) == os.path.normcase(root)
                   for item in project["roots"])
    project_id = record.get("native_project_id")
    if project_id:
        project = client.request("project/read", {"projectId": project_id})["project"]
        if not owns_workspace(project):
            raise ValueError("原生項目不屬於此工作區；不會自動換項目")
    else:
        matches = [p for p in pages(client, "project/list", limit=100)
                   if p["name"] == name and owns_workspace(p)]
        if len(matches) > 1:
            raise ValueError("同名同工作區有多個原生項目；請明確指定 native_project_id")
        if matches:
            project_id = matches[0]["id"]
        else:
            # The server deduplicates this identity if creation's reply is lost.
            key = "muse-bridge-" + hashlib.sha256((os.path.normcase(root) + "\0" + name).encode("utf-8")).hexdigest()
            project_id = client.request("project/create", {
                "name": name, "roots": [{"path": root}], "idempotencyKey": key})["project"]["id"]
        record["native_project_id"] = project_id
        persist()
    return project_id


def assign_native_project(client, thread_id, project_id):
    response = client.request("thread/metadata/update", {
        "threadId": thread_id, "projectId": project_id})
    if response["thread"].get("projectId") != project_id:
        raise RuntimeError("原生項目歸屬未獲確認；不啟動模型回合")


def writer_busy(error):
    return (isinstance(error, RPCError) and error.method == "thread/resume"
            and error.code in (-32600, -32000)
            and "already has an active writer" in str(error))


def resume_thread(client, params, emit, wait_seconds=60):
    """Wait only for an explicit pre-turn writer rejection, never retry an unknown outcome."""
    deadline = None
    while True:
        try:
            return client.request("thread/resume", params)
        except RPCError as exc:
            if not writer_busy(exc):
                raise
            if deadline is None:
                deadline = min(client.deadline, time.monotonic() + wait_seconds)
                if emit:
                    emit("thread/writer_wait", {"threadId": params["threadId"]})
            if client.cancel_check and client.cancel_check():
                raise CancelledError("等待會話寫入鎖時收到取消要求") from None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(1, remaining))
            if client.cancel_check and client.cancel_check():
                raise CancelledError("等待會話寫入鎖時收到取消要求") from None
            if time.monotonic() >= deadline:
                raise


def native_queue_dispatch(client, thread, prompt, record, persist, effort, submission_id,
                          emit=None, controls=None, model=MODEL, takeover_seconds=60):
    """Use the desktop queue first; recover a confirmed stalled submission.

    An intent is committed before enqueue. Ambiguous enqueue/consume outcomes
    are reconciled by clientId, never replayed. The owner's model/effort must
    match: queue/add has no per-message model or effort override.
    """
    thread_id = thread["id"]
    check_cancel = client.cancel_check
    client.cancel_check = None  # Cleanup RPCs must work after a cancel/timeout.
    deadline = client.deadline
    receipt = record.get("native_submission")

    def event(kind, data):
        if emit:
            emit(kind, {"threadId": thread_id, **data})

    def result(status, report, **extra):
        return {"status": status, "thread_id": thread_id, "exit_code": 1,
                "report": report, "listed": True,
                "native_submission_id": (receipt or {}).get("queued_submission_id"), **extra}

    if ((model is not None and thread.get("model") != model) or
            (effort is not None and thread.get("reasoningEffort") != effort)):
        if receipt and (receipt.get("submission_id") == submission_id or receipt.get("state") not in {
                "completed", "failed", "interrupted", "cancelled", "withdrawn", "rejected"}):
            return result("attention", "桌面設定已與派單不符，但本筆曾有原生提交紀錄；"
                          "執行結果未知，請主人先查原會話，不會自動重派或更改桌面設定。",
                          reason="native_reconciliation_required", effects_unknown=True)
        def setting(value):
            # Only setting identifiers, never arbitrary server text, enter this message.
            import re
            return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", value) else "未知"
        return result("blocked", f"派單要求 {setting(model) if model is not None else '跟隨桌面'} / {setting(effort) if effort is not None else '跟隨桌面'}；"
                      f"桌面目前 {setting(thread.get('model'))} / {setting(thread.get('reasoningEffort'))}。"
                      f"請主人把桌面切到 {setting(model) if model is not None else '跟隨桌面'} / {setting(effort) if effort is not None else '跟隨桌面'} 後另行派單；"
                      "本筆未派入，未擅改桌面設定。",
                      reason="native_settings_mismatch", effects_unknown=False)
    if receipt and receipt["submission_id"] != submission_id and receipt["state"] not in {
            "completed", "failed", "interrupted", "cancelled", "withdrawn", "rejected"}:
        return result("attention", "前筆原生訊息結果尚未對帳；不派入另一筆以免重複效果",
                      reason="native_reconciliation_required", effects_unknown=True)
    fresh = not receipt or receipt["submission_id"] != submission_id
    if fresh:
        receipt = {"submission_id": submission_id, "thread_id": thread_id,
                   "client_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "muse-bridge:" + submission_id)),
                   "state": "intent"}
        record["native_submission"] = receipt
        persist()  # Before any possible model-visible effect.
    elif receipt["thread_id"] != thread_id:
        return result("attention", "原生訊息會話身份不符；未重新派入",
                      reason="native_identity_mismatch", effects_unknown=True)

    latest = None

    def find_turn():
        nonlocal latest
        latest = None
        for turn in pages(client, "thread/turns/list", threadId=thread_id, limit=20,
                          itemsView="full", sortDirection="desc"):
            if latest is None:
                latest = turn
            if turn["id"] == receipt.get("turn_id") or any(
                    i.get("type") == "userMessage" and i.get("clientId") == receipt["client_id"]
                    for i in turn["items"]):
                return turn
        return None

    def queue_item():
        matches = [i for i in pages(client, "thread/queue/list", threadId=thread_id, limit=100)
                   if i["clientUserMessageId"] == receipt["client_id"]]
        if len(matches) > 1:
            raise RuntimeError("原生佇列出現重複 clientId；停止派發以免重播")
        return matches[0] if matches else None

    cancelled = False
    seen_items = {}
    started = False
    try:
        item = queue_item()
        turn = find_turn()
        if not item and not turn and fresh:
            if check_cancel and check_cancel():
                receipt["state"] = "cancelled"
                persist()
                return result("cancelled", "派入原生佇列前已取消", effects_unknown=False)
            try:
                item = client.request("thread/queue/add", {
                    "threadId": thread_id, "clientUserMessageId": receipt["client_id"],
                    "input": [{"type": "text", "text": prompt}]})["queuedSubmission"]
            except RPCError as exc:
                receipt["state"] = "rejected"
                receipt["failure_class"] = failure_class(exc.error)
                receipt["last_error"] = str(exc)
                persist()
                if receipt["failure_class"] == "quota":
                    return result("waiting_quota", "Codex 額度已用完；原任務保留，等待恢復後自動續跑",
                                  reason="quota_exhausted", failure_class="quota", effects_unknown=False,
                                  retry_checkpoint={"thread_id": thread_id, "completed_side_effects_preserved": True})
                raise
        elif not item and not turn and receipt["state"] != "takeover_ready":
            return result("attention", "原生派入結果不明；已保留身份，不自動重派",
                          reason="native_reconciliation_required", effects_unknown=True)
        queued_since = time.monotonic()
        if item and not turn:
            receipt.update(queued_submission_id=item["id"], state="queued")
            persist()
            event("thread/native_queued", {"submissionId": item["id"], "effort": effort})
        while True:
            commands = controls() if controls else []
            cancelled = cancelled or bool(check_cancel and check_cancel())
            for command in commands:
                if command["action"] == "cancel":
                    cancelled = True
                elif command["action"] == "steer":
                    event("control/failed", {"id": command["id"],
                          "error": "原生共用佇列沒有跨程序 steer 入口；請於桌面直接輸入，不會假報已插隊"})
            expired = time.monotonic() >= deadline
            # Allow a bounded reconciliation/delete even after the dispatch deadline.
            if expired or cancelled:
                client.deadline = max(client.deadline, time.monotonic() + 5)
                item = queue_item()
                if item:
                    deleted = client.request("thread/queue/delete", {
                        "threadId": thread_id, "queuedSubmissionId": item["id"]})["deleted"]
                    if deleted:
                        receipt["state"] = "cancelled" if cancelled else "withdrawn"
                        persist()
                        return result("cancelled" if cancelled else "blocked",
                            "已安全撤回尚未開始的原生訊息；模型未開始",
                            reason="cancelled" if cancelled else "native_queue_timeout",
                            effects_unknown=False)
                    # Lost the dequeue race: never call this a successful cancellation.
                turn = find_turn()
                if not turn and receipt["state"] == "takeover_ready":
                    receipt["state"] = "cancelled" if cancelled else "withdrawn"
                    persist()
                    return result("cancelled" if cancelled else "blocked",
                                  "原生訊息已安全撤回；未開始接管回合",
                                  reason="cancelled" if cancelled else "native_queue_timeout",
                                  effects_unknown=False)
            elif not turn:
                turn = find_turn()
            if not turn and not expired and not cancelled:
                if (receipt["state"] == "queued" and not receipt.get("takeover_delete_attempted")
                        and time.monotonic() - queued_since >= takeover_seconds
                        and latest and latest["status"] == "interrupted"
                        and latest.get("completedAt") is not None):
                    candidate = queue_item()
                    if candidate and candidate["id"] == receipt["queued_submission_id"]:
                        # Refresh the complete clientId scan after reading the queue.
                        turn = find_turn()
                        if (not turn and latest and latest["status"] == "interrupted"
                                and latest.get("completedAt") is not None):
                            receipt["takeover_delete_attempted"] = True
                            persist()
                            deleted = client.request("thread/queue/delete", {
                                "threadId": thread_id, "queuedSubmissionId": candidate["id"]}).get("deleted")
                            if deleted is True:
                                receipt["state"] = "takeover_ready"
                                persist()
                            turn = find_turn()
                if not turn and receipt["state"] == "takeover_ready":
                    if check_cancel and check_cancel():
                        receipt["state"] = "cancelled"
                        persist()
                        return result("cancelled", "原生訊息已撤回，接管前已取消", effects_unknown=False)
                    client.request("thread/resume", {"threadId": thread_id})
                    # Check again while holding the writer. Never replay a lost start response.
                    turn = find_turn()
                    if not turn:
                        receipt["state"] = "takeover_starting"
                        persist()
                        event("turn/starting", {"effort": effort})
                        turn = client.request("turn/start", {
                            "threadId": thread_id, "clientUserMessageId": receipt["client_id"],
                            "model": model, "effort": effort,
                            "input": [{"type": "text", "text": prompt}]})["turn"]
            if turn:
                if not started:
                    receipt.update(turn_id=turn["id"], state="running")
                    record["turn_id"] = turn["id"]
                    persist()
                    event("turn/started", {"threadId": thread_id, "turnId": turn["id"], "effort": effort,
                                           "transport": "native_queue"})
                    started = True
                # A foreign reader can synthesize "interrupted" for an open
                # rollout lacking its terminal record. Require durable end time.
                terminal = (turn.get("completedAt") is not None and
                            turn["status"] in {"completed", "failed", "interrupted"})
                for value in turn["items"]:
                    key = value["id"]
                    previous = seen_items.get(key)
                    if previous is None:
                        event("item/started", {"id": key, "type": value["type"],
                              **{k: value[k] for k in ("command", "status") if k in value}})
                    text = value.get("text") or value.get("aggregatedOutput") or ""
                    old = (previous or {}).get("text", "")
                    if text != old:
                        event("item/agentMessage/delta" if value["type"] == "agentMessage"
                              else "item/commandExecution/outputDelta",
                              {"itemId": key, "delta": text[len(old):] if text.startswith(old) else text,
                               "source": "native_persisted_items"})
                    # Turn termination is not evidence that compaction finished.
                    # Only its own durable completion time may advance the counter.
                    completed = (value.get("completedAtMs") is not None
                                 if value["type"] == "contextCompaction"
                                 else bool(value.get("completedAtMs")) or terminal)
                    if completed and not (previous or {}).get("completed"):
                        event("item/completed", {"id": key, "type": value["type"],
                              **{k: value[k] for k in ("status", "exitCode") if k in value}})
                    if (not terminal and value["type"] == "agentMessage"
                            and value.get("completedAtMs") is not None
                            and not (previous or {}).get("completed")):
                        fields = progress_fields(text)
                        if fields:
                            event("agent/progress", {"turnId": turn["id"], **fields})
                    seen_items[key] = {"text": text, "completed": completed}
                if terminal:
                    receipt["state"] = turn["status"]
                    persist()
                    event("turn/completed", {"status": turn["status"], "error": turn.get("error")})
                    report = "\n".join(i["text"] for i in turn["items"] if i["type"] == "agentMessage")
                    if turn.get("error"):
                        report += "\n" + str(turn["error"])
                    classified = failure_class(turn.get("error")) if turn["status"] == "failed" else None
                    if classified == "quota":
                        return result("waiting_quota", "Codex 額度已用完；原任務保留，等待恢復後自動續跑",
                                      turn_id=turn["id"], turn_status=turn["status"], reason="quota_exhausted",
                                      failure_class="quota", effects_unknown=False,
                                      retry_checkpoint={"thread_id": thread_id, "completed_side_effects_preserved": True})
                    return result("done" if turn["status"] == "completed" else
                                  "cancelled" if turn["status"] == "interrupted" else "failed",
                                  report.strip(), turn_id=turn["id"], turn_status=turn["status"],
                                  exit_code=0 if turn["status"] == "completed" else 1,
                                  effects_unknown=False,
                                  **({"failure_class": classified} if classified else {}))
            if expired:
                receipt["state"] = "attention"
                persist()
                return result("attention", "原生訊息已被取走但尚無可確認終態；不重派、不假報取消，請於桌面確認",
                              reason="native_outcome_unknown", effects_unknown=True,
                              effects_running=bool(turn), turn_id=receipt.get("turn_id"))
            if cancelled:
                event("control/failed", {"error": "訊息已被桌面取走；尚未確認停止，繼續追蹤真正終態"})
                # Do not spam the same failed cancel acknowledgement every poll.
                check_cancel = None
                controls = None
                cancelled = False
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            turn = None
    except (OSError, RuntimeError, TimeoutError) as exc:
        if receipt["state"] == "takeover_ready" and writer_busy(exc):
            raise  # Scheduler retries the confirmed-withdrawn task as waiting_writer.
        # A lost enqueue/delete/read response is not evidence of no effect.
        # Keep intent so subsequent work cannot blindly replay this submission.
        if receipt["state"] not in {"rejected", "completed", "failed", "interrupted", "cancelled", "withdrawn"}:
            receipt["state"] = "attention"
            persist()
        raise


def dispatch(client, workspace, project, prompt, record, persist, strict=False,
             effort="low", *, emit=None, controls=None, section=False, selected_thread_id=None,
             writer_wait_seconds=60, submission_id=None, desktop_only=False, progress_agreement=False, model=MODEL):
    """Persist identity before the first turn, and never fall back to a new thread."""
    # Preserve ordinary prompts and historical receipts. If a caller supplied
    # the old format, explicitly supersede that instruction for this dispatch.
    if progress_agreement and "MUSE_PROGRESS" in prompt:
        prompt += ("\n\n中途匯報只用獨立的一句人話，說清進度、卡點和下一步。"
                   "正文舊有代碼行匯報約定不適用，不要輸出進度代碼行。")
    if desktop_only and not (section and selected_thread_id and submission_id):
        raise ValueError("桌面持有模式必須指定既有桌面會話")
    if emit:
        emit("task/connecting", {"threadId": selected_thread_id or record.get("thread_id")})
    initialize(client, experimental=section)
    params = {"model": MODEL, "sandbox": "workspace-write", "approvalPolicy": "never"}
    target_id = selected_thread_id or record.get("thread_id")
    if section and not target_id:
        return {"status": "blocked", "reason": "desktop_owner_required", "exit_code": 1,
                "effects_unknown": False,
                "report": "尚未綁定桌面會話；請先在 Codex 桌面開啟會話，再用接管模式派單。"}
    project_id = None
    if target_id:
        # Verify the selected chat actually belongs to the requested directory.
        if section:
            thread = client.request("thread/read", {"threadId": target_id})["thread"]
            if Path(thread["cwd"]).resolve() != Path(workspace).resolve():
                receipt = record.get("native_submission") or {}
                if submission_id and receipt.get("submission_id") == submission_id:
                    # Recovery of an existing submission cannot certify that it never ran.
                    raise ValueError("指定的會話不屬於此工作區")
                # thread/read is read-only. This task has not sent a prompt or mutated a project.
                return {"status": "rejected", "reason": "thread_workspace_mismatch",
                        "exit_code": 1, "effects_unknown": False,
                        "thread_id": target_id, "report": "指定的會話不屬於此工作區；未派發任務。"}
            if desktop_only:
                # Prefer the desktop queue without overriding its execution policy.
                previous = record.get("thread_id")
                if previous and previous != target_id:
                    record.setdefault("history", []).append({"thread_id": previous})
                record.update(thread_id=target_id, status="ready")
                persist()
                return native_queue_dispatch(client, thread, prompt, record, persist, effort,
                                             submission_id, emit=emit, controls=controls, model=model)
            project_id = native_project(client, workspace, project, record, persist)
            if thread.get("projectId") != project_id:
                assign_native_project(client, target_id, project_id)
            receipt = record.get("native_submission")
            if submission_id and receipt and (receipt["submission_id"] == submission_id or
                    receipt["state"] not in {"completed", "failed", "interrupted", "cancelled", "withdrawn", "rejected"}):
                return native_queue_dispatch(client, thread, prompt, record, persist, effort,
                                             submission_id, emit=emit, controls=controls)
        try:
            resume_thread(client, {"threadId": target_id, **params,
                                   **({} if strict else {"cwd": workspace})}, emit, writer_wait_seconds)
        except RPCError as exc:
            if not (section and submission_id and writer_busy(exc)):
                raise
            previous = record.get("thread_id")
            if previous and previous != target_id:
                record.setdefault("history", []).append({"thread_id": previous})
            record.update(thread_id=target_id, status="ready")
            persist()
            return native_queue_dispatch(client, thread, prompt, record, persist, effort,
                                         submission_id, emit=emit, controls=controls)
        if selected_thread_id:
            previous = record.get("thread_id")
            if previous and previous != selected_thread_id:
                record.setdefault("history", []).append({"thread_id": previous})
            record.update(thread_id=selected_thread_id, status="ready")
            persist()
    else:
        record["status"] = "creating"
        persist()
        try:
            response = client.request("thread/start", {"cwd": workspace,
                                      "ephemeral": False, **params,
                                      **({"projectId": project_id} if section else {}),
                                      "config": {"model_reasoning_effort": effort}})
        except RPCError:
            # An explicit rejected RPC is not an unknown thread creation.
            record["status"] = "rejected"
            persist()
            raise
        record["thread_id"] = response["thread"]["id"]
        if section and response["thread"].get("projectId") != project_id:
            record["status"] = "project_attention"
            persist()
            raise RuntimeError("新會話原生項目歸屬未獲確認；不啟動模型回合")
        record["status"] = "ready"
        persist()
        if section:
            client.request("thread/name/set", {"threadId": record["thread_id"], "name": project})
    thread_id = record["thread_id"]
    if section:
        group(client, project, record, persist)
    elif not strict:  # Legacy caller compatibility.
        client.request("thread/name/set", {"threadId": thread_id, "name": project})
    if emit:
        emit("turn/starting", {"threadId": thread_id, "effort": effort})
    turn = client.request("turn/start", {"threadId": thread_id, "model": MODEL,
                          "effort": effort, "input": [{"type": "text", "text": prompt}]})["turn"]
    turn_id = turn["id"]
    record["turn_id"] = turn_id
    persist()
    if emit:
        emit("turn/started", {"threadId": thread_id, "turnId": turn_id, "effort": effort})
    messages = []
    interrupted = False
    if controls:
        # Once the turn exists, cancel via RPC rather than killing mid-request.
        client.cancel_check = None
    while True:
        if controls:
            for command in controls():
                if command["action"] == "cancel" and not interrupted:
                    client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
                    interrupted = True
                    client.deadline = min(client.deadline, time.monotonic() + 10)
                    emit("control/accepted", command)
                elif command["action"] == "steer" and not interrupted:
                    try:
                        client.request("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
                                       "input": [{"type": "text", "text": command["text"]}]})
                    except RPCError as exc:
                        emit("control/failed", {"id": command["id"], "error": str(exc)})
                    else:
                        emit("control/accepted", {"id": command["id"], "action": "steer"})
        try:
            event = client.notification(.25) if controls else client.notification()
        except TimeoutError:
            if controls and time.monotonic() < client.deadline:
                continue
            raise
        params = event.get("params", {})
        if params.get("threadId") != thread_id or params.get("turnId", turn_id) != turn_id:
            continue
        method = event.get("method", "")
        if method == "item/completed":
            item = params["item"]
            if item.get("type") == "agentMessage" and item.get("text", "").strip():
                messages.append(item["text"])
        if (emit and method == "item/completed" and params.get("turnId") == turn_id
                and params["item"].get("type") == "agentMessage"):
            fields = progress_fields(params["item"].get("text") or "")
            if fields:
                emit("agent/progress", {"threadId": thread_id, "turnId": turn_id, **fields})
        if emit and method in {"item/started", "item/completed", "item/agentMessage/delta",
                               "item/commandExecution/outputDelta", "item/fileChange/outputDelta",
                               "item/reasoning/summaryTextDelta", "item/plan/delta", "turn/plan/updated",
                               "item/mcpToolCall/progress", "error"}:
            if method in {"item/started", "item/completed"}:
                item = params["item"]
                params = {k: item[k] for k in ("id", "type", "command", "status", "exitCode") if k in item}
            emit(method, params)
        if method == "turn/completed" and params["turn"]["id"] == turn_id:
            turn = params["turn"]
            if emit:
                emit(method, {"status": turn["status"], "error": turn.get("error")})
            break
    if section:
        client.request("thread/unsubscribe", {"threadId": thread_id})
        listed = True  # Group move was acknowledged; desktop visibility is separate.
    else:
        listed = any(t["id"] == thread_id for t in pages(
            client, "thread/list", cwd=workspace, limit=100,
            sourceKinds=["cli", "vscode", "exec", "appServer", "unknown"]))
    report = "\n".join(messages)
    if turn.get("error"):
        report += "\n" + (turn["error"].get("message") or str(turn["error"]))
    return {"thread_id": thread_id, "turn_id": turn_id, "turn_status": turn["status"],
            "listed": listed, "report": report.strip(),
            **({"failure_class": failure_class(turn.get("error"))} if turn["status"] == "failed" else {}),
            "exit_code": 0 if turn["status"] == "completed" and listed else 1}
