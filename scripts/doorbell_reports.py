"""Bounded untrusted reports. Callers serialize accept/tick with MUTATION_LOCK."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from chief_cat_doorbell import save

MESSAGES = {
    "progress": "操作員回報進度；尚未獨立驗證。",
    "blocked": "操作員回報阻塞；需要獨立查證。",
    "decision": "操作員請求決策；需要獨立查證。",
    "deviation": "操作員回報偏航；需要獨立查證。",
    "unknown": "進度或通知結果未知；需要獨立查證。",
}
TOPICS = {
    "milestone": "已到一個里程碑",
    "finding": "有新發現",
    "blocker": "有阻塞",
    "next": "已確認下一步",
}
ATTENTION = {"blocked", "decision", "deviation"}
INTERVAL = 30
STALE_SECONDS = 120


class Conflict(ValueError):
    pass


def read(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("回報資料格式無效")
    return value


def binding(root, task_id, thread_id, turn_id):
    if (not isinstance(task_id, str) or not task_id.endswith(".json")
            or Path(task_id).name != task_id or any(c in task_id for c in "/\\:")
            or task_id in {".json", "..json"}):
        raise ValueError("task_id 無效")
    if (root / "local-done" / task_id).exists():
        raise Conflict("任務已結束")
    path = root / "local-pending" / task_id
    if not path.exists():
        raise Conflict("缺少獨立任務綁定")
    record = read(path)
    if record.get("status") != "running":
        raise Conflict("任務不在可回報狀態")
    for key, value in (("thread_id", thread_id), ("turn_id", turn_id)):
        if not isinstance(value, str) or not value or record.get(key) != value:
            raise Conflict("缺少或不符合獨立 thread/turn 綁定")


def initial(task_id, thread_id, turn_id, clock):
    return {"task_id": task_id, "thread_id": thread_id, "turn_id": turn_id,
            "status": "unknown", "message": MESSAGES["unknown"], "received_at": clock,
            "max_seq": 0, "untrusted": True, "requires_independent_evidence": True,
            "needs_attention": False, "stale": False, "last_attention_at": None,
            "pending_attention": False, "pending_events": [], "delivery_status": "not_requested",
            "delivery_unknown": False}


def public(report):
    return {k: v for k, v in report.items()
            if k not in {"last_attention_at", "pending_attention", "pending_events"}}


def enqueue(root, report, kind):
    event_id = uuid.uuid4().hex
    event = {"report_id": event_id, "kind": kind,
             "data": {**public(report), "report_id": event_id, "delivery_status": "unknown"}}
    # Coalesce only unsent attention of the same kind; normal progress never enters here.
    report["pending_events"] = [
        e for e in report["pending_events"]
        if e["kind"] != kind or (root / "report-event-receipts" / (e["report_id"] + ".json")).exists()
    ] + [event]
    report["pending_attention"] = True
    report["delivery_status"] = "unknown"


def accept(root, data, emit, clock=None):
    clock = time.time() if clock is None else clock
    if set(data) - {"task_id", "thread_id", "turn_id", "seq", "status", "text", "topic"}:
        raise ValueError("不接受額外欄位")
    if not isinstance(data.get("text", ""), str) or len(data.get("text", "")) > 200:
        raise ValueError("進度原文上限 200 字；原文不保存")
    status = data.get("status")
    if not isinstance(status, str) or status not in ATTENTION | {"progress"}:
        raise ValueError("進度狀態不在白名單")
    topic = data.get("topic")
    if topic is not None and (not isinstance(topic, str) or topic not in TOPICS):
        raise ValueError("匯報主題不在白名單")
    seq = data.get("seq")
    if type(seq) is not int or seq <= 0:
        raise ValueError("seq 必須是正整數")
    task_id = data.get("task_id")
    binding(root, task_id, data.get("thread_id"), data.get("turn_id"))
    directory = root / "task-reports"
    directory.mkdir(exist_ok=True)
    path = directory / task_id
    previous = read(path) if path.exists() else {}
    same_turn = all(previous.get(k) == data[k] for k in ("thread_id", "turn_id"))
    report = previous if same_turn else initial(task_id, data["thread_id"], data["turn_id"], clock)
    if seq <= report.get("max_seq", 0):
        return report  # No timestamp, stale, pending, receipt, or event mutation on replay.
    report.setdefault("pending_events", [])
    report.update(max_seq=seq, received_at=clock, reported_status=status)
    if not report["stale"] and not report["needs_attention"]:
        report.update(status=status, message=MESSAGES[status])
    if topic is None:
        report.pop("topic", None)
        report.pop("summary", None)
    else:
        report.update(topic=topic, summary=TOPICS[topic] + "（自述，未核驗）")
    if status in ATTENTION:
        report.update(needs_attention=True, attention_status=status)
        if not report["stale"]:
            report.update(status=status, message=MESSAGES[status])
        enqueue(root, report, "task/progress")
    save(path, report)
    flush(path, report, emit, clock)
    return report


def flush(path, report, emit, clock):
    pending = report.get("pending_events", [])
    for event in list(pending):
        directory = path.parent.parent / "report-event-receipts"
        directory.mkdir(exist_ok=True)
        receipt = directory / (event["report_id"] + ".json")
        if receipt.exists():
            try:
                result = read(receipt)
            except (OSError, ValueError, UnicodeError):
                result = {}  # Torn/inaccessible claim is uncertain, never permission to resend.
            if result.get("delivery_status") == "recorded_local":
                pending.remove(event)
                report.update(delivery_status="recorded_local", last_attention_at=result["time"])
            else:
                report.update(delivery_status="unknown", delivery_unknown=True, needs_attention=True,
                              status="unknown", message=MESSAGES["unknown"])
            continue  # Claimed but uncertain: never blindly repeat the emission.
        last = report["last_attention_at"]
        if event["kind"] != "task/stale" and last is not None and clock - last < INTERVAL:
            continue
        # Exclusive creation is the durable, per-event claim before any side effect.
        try:
            with receipt.open("x", encoding="utf-8") as stream:
                json.dump({"report_id": event["report_id"], "delivery_status": "unknown", "time": clock}, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            report.update(delivery_status="unknown", delivery_unknown=True, needs_attention=True,
                          status="unknown", message=MESSAGES["unknown"])
            continue
        report["delivery_status"] = "unknown"
        save(path, report)
        emit(report["task_id"], event["kind"], event["data"])
        save(receipt, {"report_id": event["report_id"], "delivery_status": "recorded_local", "time": clock})
        pending.remove(event)
        report.update(last_attention_at=clock, delivery_status="recorded_local")
    report["pending_attention"] = bool(pending)
    if report.get("delivery_unknown"):
        report.update(delivery_status="unknown", needs_attention=True,
                      status="unknown", message=MESSAGES["unknown"])
    save(path, report)


def check_report(report):
    # Validate fields used by tick/flush before either can rewrite a malformed file.
    for key in ("task_id", "thread_id", "turn_id", "stale", "received_at",
                "needs_attention", "last_attention_at", "pending_events"):
        report[key]
    if (type(report["stale"]) is not bool or type(report["needs_attention"]) is not bool
            or type(report["received_at"]) not in (int, float)
            or (report["last_attention_at"] is not None
                and type(report["last_attention_at"]) not in (int, float))
            or not isinstance(report["pending_events"], list)):
        raise ValueError("回報資料格式無效")
    for event in report["pending_events"]:
        if (not isinstance(event, dict) or not isinstance(event["report_id"], str)
                or len(event["report_id"]) != 32
                or any(c not in "0123456789abcdef" for c in event["report_id"])
                or event["kind"] not in {"task/progress", "task/stale"}
                or not isinstance(event["data"], dict)):
            raise ValueError("回報事件格式無效")


def file_error(root, path, emit, clock):
    # Stable opaque identity: never put a filename, content, or exception into the alert.
    report_id = "file-" + hashlib.sha256(path.relative_to(root).as_posix().encode("utf-8")).hexdigest()
    directory = root / "report-file-errors"
    directory.mkdir(exist_ok=True)
    receipt = directory / (report_id + ".json")
    event = {"report_id": report_id, "status": "unknown", "needs_attention": True,
             "message": "單筆進度資料不可讀；需要獨立查證。", "untrusted": True,
             "requires_independent_evidence": True, "delivery_status": "unknown"}
    try:
        with receipt.open("x", encoding="utf-8") as stream:
            json.dump(event, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        return  # Also covers an uncertain/torn claim; never blindly resend it.
    emit(None, "reporting/error", event)
    save(receipt, {**event, "delivery_status": "recorded_local", "time": clock})


def tick(root, emit, clock=None):
    """Flush local events, never resend uncertain claims; silence is unknown, not running."""
    clock = time.time() if clock is None else clock
    changed = []
    directory = root / "task-reports"
    failed_pending = set()
    for journal_path in sorted((root / "local-pending").glob("*.json")):
        failure_path = journal_path
        try:
            journal = read(journal_path)
            try:
                binding(root, journal_path.name, journal.get("thread_id"), journal.get("turn_id"))
            except Conflict:
                continue
            path = directory / journal_path.name
            failure_path = path
            previous = read(path) if path.exists() else {}
            if path.exists():
                check_report(previous)
            if all(previous.get(k) == journal[k] for k in ("thread_id", "turn_id")):
                continue
            timestamp = journal.get("progress_at")
            if not isinstance(timestamp, str):
                continue
            try:
                started = datetime.fromisoformat(timestamp)
            except ValueError:
                continue
            if started.tzinfo is None:
                continue
            directory.mkdir(exist_ok=True)
            save(path, initial(journal_path.name, journal["thread_id"], journal["turn_id"], started.timestamp()))
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            file_error(root, failure_path, emit, clock)
            if failure_path == journal_path:
                failed_pending.add(journal_path.name)
    for path in sorted(directory.glob("*.json")):
        if path.name in failed_pending:
            continue
        try:
            report = read(path)
            check_report(report)
            try:
                binding(root, path.name, report["thread_id"], report["turn_id"])
            except Conflict:
                continue
            flush(path, report, emit, clock)
            if not report["stale"] and clock - report["received_at"] >= STALE_SECONDS:
                report.update(status="unknown", message=MESSAGES["unknown"], stale=True, needs_attention=True)
                enqueue(root, report, "task/stale")
                save(path, report)
                flush(path, report, emit, clock)
                changed.append(public(report))
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            file_error(root, path, emit, clock)
    return changed
