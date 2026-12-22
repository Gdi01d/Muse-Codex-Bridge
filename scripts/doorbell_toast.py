"""One-shot, privacy-safe Windows terminal notifications; no task replay."""
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from xml.sax.saxutils import escape

SUMMARIES = {
    "done": "任務已完成；詳情請回橋接器查看。",
    "failed": "任務執行失敗；請回橋接器查看原因。",
    "blocked": "任務受阻；請回橋接器處理。",
    "cancelled": "任務已取消；既有操作不會自動回滾。",
}


def stamp():
    return {"utc": datetime.now(timezone.utc).isoformat(), "monotonic_ns": time.monotonic_ns()}


def payload(project, status):
    # Keep the interface, but never display project metadata or terminal details.
    return "任務通知", "有任務狀態更新，請返回查看。"


def send_windows(title, body):
    """Return OS submission acknowledgement, NOT proof the banner was displayed."""
    if os.name != "nt":
        return {"status": "failed", "reason": "unsupported_platform"}
    xml = ("<toast><visual><binding template='ToastGeneric'><text>" + escape(title)
           + "</text><text>" + escape(body) + "</text></binding></visual></toast>")
    encoded_xml = base64.b64encode(xml.encode("utf-8")).decode("ascii")
    script = r'''
$ErrorActionPreference = 'Stop'
try {
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null
  $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
  $xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('XML_DATA')))
  $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.WindowsPowerShell')
  $toast = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]::new($xml)
  $notifier.Show($toast)
  [Console]::Write('submitted')
} catch {
  [Console]::Write(('winrt_hresult_' + $_.Exception.GetBaseException().HResult)); exit 3
}
'''.replace("XML_DATA", encoded_xml)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, text=True, timeout=6, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"status": "failed", "reason": "submission_timeout_effect_unknown"}
    except OSError:
        return {"status": "failed", "reason": "powershell_unavailable"}
    if result.returncode == 0 and result.stdout.strip() == "submitted":
        return {"status": "submitted", "display_confirmed": False}
    code = result.stdout.strip()
    if not re.fullmatch(r"disabled_by_windows|winrt_hresult_-?[0-9]+", code):
        code = "powershell_failed"
    return {"status": "failed", "reason": code}


def schedule(root, task_id, project, status, terminal_stamp, *, event_id=None):
    """Claim before sending, run outside queue workers, never retry after uncertainty.

    NO_TOAST disables future notifications (default enabled). A disabled receipt
    is still a consumed decision, so enabling later never replays old tasks.
    """
    if status not in SUMMARIES:
        return
    root = Path(root)
    from doorbell_queue_server import append_event
    receipt = None
    def record(value):
        temporary = receipt.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, receipt)

    try:
        directory = root / "toast-receipts"
        directory.mkdir(exist_ok=True)
        receipt = directory / (hashlib.sha256(task_id.encode("utf-8")).hexdigest() + ".json")
        claimed = {"task_id": task_id, "event_id": event_id, "terminal_status": status, "terminal_persisted": terminal_stamp,
                   "clock": "time.monotonic_ns", "pid": os.getpid(), "status": "claimed"}
        try:
            with receipt.open("x", encoding="utf-8") as stream:
                json.dump(claimed, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            return
        if (root / "NO_TOAST").exists():
            value = {**claimed, "status": "disabled", "acknowledged": stamp()}
            record(value)
            append_event(root, task_id, "toast/completed", value)
            return
    except OSError:
        # Task and queue are already terminal; notification storage failure is isolated.
        try:
            append_event(root, task_id, "toast/completed", {
                "status": "failed", "reason": "receipt_storage_failed",
                "terminal_persisted": terminal_stamp, "acknowledged": stamp()})
        except OSError:
            pass
        return

    def deliver():
        value = {**claimed, "send_started": stamp()}
        try:
            record(value)
            append_event(root, task_id, "toast/started", value)
            title, body = payload(project, status)
            answer = send_windows(title, body)
            value.update(answer, acknowledged=stamp())
            value["persist_to_send_ms"] = (value["send_started"]["monotonic_ns"]
                                          - terminal_stamp["monotonic_ns"]) / 1e6
            value["send_to_ack_ms"] = (value["acknowledged"]["monotonic_ns"]
                                      - value["send_started"]["monotonic_ns"]) / 1e6
            record(value)
            append_event(root, task_id, "toast/completed", value)
        except Exception as exc:
            # Never persist raw exceptions/OS output: they can contain private content.
            value.update(status="failed", reason=type(exc).__name__, acknowledged=stamp())
            try:
                record(value)
                append_event(root, task_id, "toast/completed", value)
            except OSError:
                pass

    try:
        worker = threading.Thread(target=deliver, name="bridge-toast", daemon=True)
        worker.start()
        return worker
    except RuntimeError:
        value = {**claimed, "status": "failed", "reason": "thread_start_failed", "acknowledged": stamp()}
        try:
            record(value)
            append_event(root, task_id, "toast/completed", value)
        except OSError:
            pass
