# muse-codex-bridge | Author: Gdi01d
"""Local scheduler: two slots, durable claims, independent-project failure isolation."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import threading
import time

from chief_cat_doorbell import digest, now, save
from doorbell_toast import schedule as schedule_toast, stamp
from doorbell_appserver import CancelledError, Client, RPCError, dispatch, failure_class, writer_busy


WRITER_RETRY_LIMIT = 26  # Retries after the initial attempt; absolute deadline may win first.
NATIVE_TERMINAL_STATES = {"completed", "failed", "interrupted", "cancelled", "withdrawn", "rejected"}


def workspace_key(value):
    return os.path.normcase(str(Path(value).resolve()))


def validate(data, default_workspace):
    if not isinstance(data, dict):
        raise ValueError("請提交 JSON 物件")
    project = data.get("project", default_workspace)
    workspace = data.get("workspace", default_workspace)
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project 必須是非空字串")
    if not isinstance(data.get("spec"), str) or not data["spec"].strip():
        raise ValueError("spec 必須是非空字串")
    if not isinstance(workspace, str) or not Path(workspace).is_absolute() or not Path(workspace).is_dir():
        raise ValueError("workspace 必須是存在的絕對目錄")
    priority = data.get("priority", 0)
    if type(priority) is not int or not -100 <= priority <= 100:
        raise ValueError("priority 必須是 -100..100 的整數")
    effort = data.get("effort", "low")
    if not (effort is None and data.get("desktop_only") is True) and (
            not isinstance(effort, str) or not effort.strip() or len(effort) > 64):
        raise ValueError("effort 必須是 1..64 字元的自訂推理等級")
    mode = data.get("mode", "continue")
    if mode not in {"continue", "existing", "new"}:
        raise ValueError("mode 必須是 continue、existing 或 new")
    if "model" in data and (data.get("desktop_only") is not True or
            (data["model"] is not None and (not isinstance(data["model"], str) or
             not 1 <= len(data["model"]) <= 64 or not all(c.isascii() and (c.isalnum() or c in "._-") for c in data["model"])))):
        raise ValueError("model 只適用於桌面派單，須為有效模型識別碼或跟隨桌面")
    if type(data.get("desktop_only", False)) is not bool:
        raise ValueError("desktop_only 必須是布林值")
    if data.get("desktop_only") and mode != "existing":
        raise ValueError("desktop_only 必須搭配 mode=existing，由主人先在桌面開啟會話")
    if mode == "new" and "handoff" in data:
        from doorbell_rotation import validate_card
        validate_card(data["handoff"])
        if data.get("confirmed_new") is not True:
            raise ValueError("換會話需要主人確認 confirmed_new=true")
    if mode == "new" and data.get("thread_id"):
        raise ValueError("開新聊天不能同時指定 thread_id")
    if mode == "existing" and not data.get("thread_id"):
        raise ValueError("選已有聊天需要 thread_id")
    if data.get("thread_id") is not None and (not isinstance(data["thread_id"], str)
                                               or not data["thread_id"].strip()):
        raise ValueError("thread_id 必須是非空字串")
    return project, workspace_key(workspace), priority


def drain(state, path, *, mutation_lock=None, on_scan=None):
    """Caller holds OS queue lock; claims are written before starting workers."""
    if mutation_lock is None:
        from doorbell_queue_server import MUTATION_LOCK
        mutation_lock = MUTATION_LOCK
    root = path.parent
    queue = root / "local-queue"
    if not queue.exists():
        if on_scan is not None:
            on_scan()
        return False
    done, pending, cancelled = (root / name for name in
                                ("local-done", "local-pending", "local-cancel"))
    for directory in (done, pending, cancelled):
        directory.mkdir(exist_ok=True)
    projects_path = root / "appserver-projects.json"
    projects = json.loads(projects_path.read_text(encoding="utf-8")) if projects_path.exists() else {}
    registry_lock = threading.RLock()
    modern = state.get("local_bridge", False)

    def persist():
        with registry_lock:
            save(projects_path, {p: dict(r) for p, r in projects.items()})

    def event(task, kind, value):
        from doorbell_queue_server import MUTATION_LOCK, append_event
        journal_path = pending / task.name
        if kind in {"task/connecting", "thread/native_queued", "turn/starting", "turn/started"} and journal_path.exists():
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            save(journal_path, {**journal, "stage": kind, "progress_at": now(),
                                "thread_id": value.get("threadId") or journal.get("thread_id"),
                                "turn_id": value.get("turnId") if kind == "turn/started" else None,
                                **({"transport": value.get("transport", "direct")}
                                   if kind == "turn/started" else {})})
        if kind == "turn/started" and value.get("transport") == "native_queue" and value.get("turnId"):
            from doorbell_desktop import record_connection
            record_connection(root, "dispatch")
        if kind == "agent/progress":
            from doorbell_reports import accept
            try:
                with MUTATION_LOCK:
                    accept(root, {"task_id": task.name, "thread_id": value["threadId"],
                                  "turn_id": value["turnId"], **{k: value[k] for k in
                                  ("seq", "status", "topic")}},
                           lambda name, kind, data: append_event(root, name, kind, data))
            except (OSError, ValueError, RuntimeError):
                append_event(root, task.name, "reporting/unavailable", {"status": "unknown"})
            return
        if kind == "item/completed":
            item = value.get("item", value)
            if item.get("type") == "contextCompaction" and item.get("id"):
                from doorbell_context import observe
                binding = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
                thread = value.get("threadId") or binding.get("thread_id")
                if thread:
                    try:
                        observe(root, thread, item["id"])
                    except (OSError, ValueError, RuntimeError) as exc:
                        # Advisory accounting cannot change a completed model task.
                        append_event(root, task.name, "context/unavailable", {"reason": type(exc).__name__})
        return append_event(root, task.name, kind, value, return_event_id=kind == "task/completed")

    def finish(task, data, project, workspace, result):
        journal_path = pending / task.name
        binding = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
        result = {**result, **{key: result.get(key) or binding.get(key)
                              for key in ("thread_id", "turn_id")}}
        save(done / task.name, {"title": data.get("title", ""), "project": project,
             "workspace": workspace, "completed_at": now(), "request": data, **result})
        if modern:
            # Timestamp only AFTER the actual terminal result reached the OS durability barrier.
            with (done / task.name).open("r+b") as stream:
                os.fsync(stream.fileno())
            terminal_stamp = stamp()
        summary = {key: result[key] for key in
                   ("status", "reason", "retries", "writer_deadline", "last_error",
                    "effects_unknown", "effects_running", "native_submission_id", "failure_class",
                    "appserver_exited", "stage") if key in result}
        save(pending / task.name, {**summary, "project": project,
                                  "workspace": workspace, "thread_id": result.get("thread_id"),
                                  "turn_id": result.get("turn_id")})
        task.unlink()
        if modern:
            terminal_event_id = event(task, "task/completed", {"status": result["status"], "result_id": task.name,
                  "terminal_persisted": terminal_stamp,
                  **{k: result[k] for k in ("reason", "failure_class") if k in result}})
            schedule_toast(root, task.name, project, result["status"], terminal_stamp, event_id=terminal_event_id)

    def writer_terminal(task, journal):
        # Only a known pre-turn refusal with an exited child is safe to archive.
        if (journal.get("effects_unknown") is not False or journal.get("effects_running")
                or journal.get("appserver_exited") is not True):
            return None
        result = {key: journal[key] for key in
                  ("thread_id", "retries", "writer_deadline", "last_error") if key in journal}
        result.update(exit_code=1, effects_unknown=False, appserver_exited=True,
                      stage="task/completed")
        if (cancelled / task.name).exists() or (root / "STOP").exists():
            return {**result, "status": "cancelled", "report": "已取消等鎖；模型未開始"}
        if (journal["status"] == "writer_attention"
                or time.time() >= journal["writer_deadline"]
                or journal["retries"] >= WRITER_RETRY_LIMIT):
            return {**result, "status": "blocked", "reason": "writer_timeout",
                    "report": "等待原會話寫入鎖已達期限或重試上限；模型未開始，不再自動重試"}
        return None

    def native_attention(record, report):
        receipt = record.get("native_submission")
        if not modern or not receipt or receipt.get("state") in NATIVE_TERMINAL_STATES:
            return None
        return {"status": "attention", "reason": "native_outcome_unknown", "exit_code": 1,
                "effects_unknown": True,
                "effects_running": bool(receipt.get("turn_id")) or receipt.get("state") == "running",
                "native_submission_id": receipt.get("queued_submission_id"),
                "thread_id": receipt.get("thread_id") or record.get("thread_id"),
                "report": report}

    def execute(task, data, project, workspace, record, recovering_native=False):
        client = None
        result = None
        lock_error = None
        previous = json.loads((pending / task.name).read_text(encoding="utf-8")) if (pending / task.name).exists() else {}
        try:
            if not recovering_native and ((cancelled / task.name).exists() or (root / "STOP").exists()):
                raise CancelledError("派發前已取消")
            executable = ((shutil.which("codex.exe") or shutil.which("codex.cmd"))
                          if os.name == "nt" else shutil.which("codex"))
            if not executable:
                raise RuntimeError("找不到 codex，未切換模型")
            client = Client([executable, "app-server", "--stdio"], data.get("timeout", 1800), workspace)
            cancellation_requested = lambda: (cancelled / task.name).exists() or (root / "STOP").exists()
            # Existing native work needs cleanup RPCs even before native dispatch
            # disables transport cancellation. Deliver cancellation via controls.
            client.cancel_check = None if recovering_native else cancellation_requested
            if modern:
                seen_controls = set()
                def controls():
                    out = []
                    if client_cancel() and "cancel" not in seen_controls:
                        out.append({"action": "cancel", "id": "cancel"})
                        seen_controls.add("cancel")
                    control_dir = root / "controls" / task.name
                    for control in sorted(control_dir.glob("*.json")):
                        if control.name in seen_controls:
                            continue
                        # Durable consumed marker before applying, never replay unknown steer.
                        marker = control.with_suffix(".claimed")
                        if marker.exists():
                            continue
                        with marker.open("x", encoding="utf-8") as stream:
                            stream.write(now())
                        seen_controls.add(control.name)
                        out.append(json.loads(control.read_text(encoding="utf-8")))
                    return out
                client_cancel = cancellation_requested
                prompt = data["spec"]
                if previous.get("quota_resume") is True:
                    prompt += "\n\n續跑檢查點：額度恢復後繼續此原任務。先核對前一回合已完成內容，只做未完成部分；不要重做任何已完成副作用。"
                if data.get("mode") == "new" and "handoff" in data:
                    from doorbell_rotation import render_card
                    prompt = render_card(data["handoff"]) + "\n\n## 本輪任務\n" + prompt
                result = dispatch(client, workspace, project, prompt, record, persist,
                                  strict=bool(data.get("thread_id")), effort=data.get("effort", "low"),
                                  section=True, controls=controls,
                                  selected_thread_id=data.get("thread_id") or record.get("thread_id"),
                                  emit=lambda k, v: event(task, k, v), writer_wait_seconds=0,
                                  submission_id=(task.name + (":quota:" + str(previous.get("quota_checks", 0))
                                                 if previous.get("quota_resume") is True else "")),
                                  progress_agreement=True,
                                  **({"model": data["model"]} if "model" in data else {}),
                                  **({"desktop_only": True} if data.get("desktop_only") else {}))
            elif data.get("desktop_only"):
                raise ValueError("桌面持有模式需要新版橋接佇列")
            else:
                result = dispatch(client, workspace, project, data["spec"], record, persist)
            # Native queue dispatch owns cancellation/effect certainty after submission.
            if "status" not in result:
                result["status"] = ("cancelled" if result.get("turn_status") == "interrupted" else
                                    "done" if result["exit_code"] == 0 else "failed")
        except CancelledError:
            result = native_attention(record, "原生訊息尚無可確認終態；不假報取消，請於桌面確認")
            if result is None:
                result = {"status": "cancelled", "exit_code": 1,
                          "effects_unknown": client is not None,
                          "report": "已取消；已產生的效果不會自動回滾。"}
        except Exception as exc:
            report = f"執行失敗：{type(exc).__name__}: {exc}"
            result = native_attention(record, report)
            receipt = record.get("native_submission") or {}
            if modern and writer_busy(exc) and receipt.get("state") == "takeover_ready":
                lock_error = str(exc)
            elif result is not None:
                pass  # Never replay a still-unresolved native submission as writer busy.
            elif modern and isinstance(exc, RPCError) and failure_class(exc.error) == "quota":
                result = {"status": "waiting_quota", "reason": "quota_exhausted", "failure_class": "quota",
                          "effects_unknown": False, "thread_id": data.get("thread_id") or record.get("thread_id"),
                          "report": "Codex 額度已用完；原任務保留，等待恢復後自動續跑",
                          "retry_checkpoint": {"thread_id": data.get("thread_id") or record.get("thread_id"),
                                               "completed_side_effects_preserved": True}}
            elif modern and writer_busy(exc):
                lock_error = str(exc)
            else:
                result = {"status": "failed", "exit_code": 1, "effects_unknown": client is not None,
                          "report": report}
        finally:
            if client is not None:
                # No terminal result or directory release before actual child exit.
                client.close()
                if modern and client.output_cleanup_pending is True:
                    event(task, "task/output_cleanup_pending", {
                        "message": "子程序已退出；繼承輸出句柄尚未關閉，不阻塞隊列或重播任務"})
        if lock_error is not None:
            journal_path = pending / task.name
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            journal.update(status="waiting_writer", stage="thread/writer_wait",
                           next_retry_at=time.time() + 2, last_error=lock_error,
                           thread_id=data.get("thread_id") or record.get("thread_id"),
                           effects_unknown=False, appserver_exited=True)
            terminal = writer_terminal(task, journal)
            if terminal is not None:
                finish(task, data, project, workspace, terminal)
                return
            save(journal_path, journal)
            event(task, "task/waiting_writer", {"threadId": data.get("thread_id") or record.get("thread_id"),
                  "retry_seconds": 2, "attempt": journal["retries"] + 1,
                  "error": lock_error, "message": "等待桌面會話釋放；未開始模型回合，可取消"})
            return
        if result.get("status") == "waiting_quota" and modern:
            journal_path = pending / task.name
            checkpoint = {"status": "waiting_quota", "stage": "等額度恢復", "failure_class": "quota",
                          "next_retry_at": time.time() + min(300, 15 * 2 ** min(int(previous.get("quota_checks", 0)), 4)),
                          "quota_checks": int(previous.get("quota_checks", 0)) + 1,
                          "retry_checkpoint": result.get("retry_checkpoint"), "thread_id": result.get("thread_id"),
                          "turn_id": result.get("turn_id"), "project": project, "workspace": workspace,
                          "effects_unknown": False, "appserver_exited": True}
            save(journal_path, checkpoint)
            event(task, "task/waiting_quota", {"project": project, "next_retry_at": checkpoint["next_retry_at"],
                                                "message": "額度用完，保留原任務等待恢復"})
            return
        if modern and data.get("mode") == "new" and "handoff" in data:
            with registry_lock:
                if result.get("status") != "done":
                    record["rotation_attention"] = True
                else:
                    record.pop("rotation_attention", None)
                persist()
        result["appserver_exited"] = True
        result.setdefault("thread_id", data.get("thread_id") or record.get("thread_id"))
        finish(task, data, project, workspace, result)

    def native_recovery(task, data, journal):
        """Only reconnect a proven existing native submission, never a writer/intent."""
        if (not modern or journal.get("status") != "running"
                or journal.get("transport") not in (None, "native_queue")):
            return False
        project = data.get("project", state["workspace"])
        workspace = data.get("workspace", state["workspace"])
        record = projects.get(project, {})
        receipt = record.get("native_submission") or {}
        thread = journal.get("thread_id")
        return bool(thread and receipt.get("client_id")
                    and receipt.get("queued_submission_id")
                    and receipt.get("state") in {"queued", "running", "attention", "takeover_ready"}
                    and receipt.get("submission_id") == task.name
                    and receipt.get("thread_id") == thread == record.get("thread_id")
                    and (not data.get("thread_id") or data["thread_id"] == thread)
                    and journal.get("project") == project
                    and journal.get("workspace") == record.get("workspace") == workspace_key(workspace)
                    and journal.get("spec_sha256") == digest(data.get("spec", "")))

    def other_recovery_blocker(task, project, workspace):
        # Exclude sources, not project/workspace keys: another receipt or journal
        # sharing either key must still block recovery.
        for journal_path in pending.glob("*.json"):
            if journal_path.name == task.name:
                continue
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            if (journal.get("status") == "running" or journal.get("effects_unknown")
                    or journal.get("effects_running")) and (
                    journal.get("project") == project or
                    (journal.get("workspace") and workspace_key(journal["workspace"]) == workspace)):
                return True
        for key, record in projects.items():
            if key != project and not (record.get("workspace") and
                                       workspace_key(record["workspace"]) == workspace):
                continue
            if record.get("rotation_attention"):
                return True
            receipt = record.get("native_submission")
            if key != project and receipt and receipt.get("state") not in NATIVE_TERMINAL_STATES:
                return True
        return False

    active = {}
    handled = False
    unresolved = False
    with ThreadPoolExecutor(max_workers=2) as workers:
        while True:
            for name, (future, _, _) in list(active.items()):
                if future.done():
                    future.result()
                    del active[name]
            candidates = []
            blocked_projects, blocked_workspaces = set(), set()
            if modern:
                # Completed tracking is not evidence that external effects have stopped.
                for journal_path in pending.glob("*.json"):
                    journal = json.loads(journal_path.read_text(encoding="utf-8"))
                    if journal.get("effects_unknown") or journal.get("effects_running"):
                        if journal.get("project"):
                            blocked_projects.add(journal["project"])
                        if journal.get("workspace"):
                            blocked_workspaces.add(workspace_key(journal["workspace"]))
                with registry_lock:
                    for project, record in projects.items():
                        if record.get("rotation_attention"):
                            blocked_projects.add(project)
                            if record.get("workspace"):
                                blocked_workspaces.add(workspace_key(record["workspace"]))
                        receipt = record.get("native_submission")
                        if receipt and receipt.get("state") not in NATIVE_TERMINAL_STATES:
                            blocked_projects.add(project)
                            if record.get("workspace"):
                                blocked_workspaces.add(workspace_key(record["workspace"]))
            block_all = False
            for task in sorted(queue.glob("*.json")):
                with mutation_lock:
                    if task.name in active:
                        continue
                    if (done / task.name).exists():
                        task.unlink()
                        handled = True
                        continue
                    if (pending / task.name).exists():
                        journal_path = pending / task.name
                        journal = json.loads(journal_path.read_text(encoding="utf-8"))
                        original = json.loads(task.read_text(encoding="utf-8"))
                        if native_recovery(task, original, journal):
                            pass  # Tracking only; dispatch must reuse this exact receipt.
                        elif (modern and journal.get("status") in {"waiting_writer", "writer_attention", "waiting_quota"}
                                and journal.get("effects_unknown") is False
                                and not journal.get("effects_running")
                                and journal.get("appserver_exited") is True):
                            if journal.get("status") != "waiting_quota":
                                terminal = writer_terminal(task, journal)
                            else:
                                terminal = None
                            if terminal is not None:
                                finish(task, original, journal.get("project"), journal.get("workspace"), terminal)
                                handled = True
                                continue
                            if time.time() < journal["next_retry_at"]:
                                blocked_projects.add(journal["project"])
                                blocked_workspaces.add(journal["workspace"])
                                continue
                            # Explicit pre-turn rejection: retry the same identity only.
                        else:
                            unresolved = True
                            if not journal.get("project") or not journal.get("workspace"):
                                if not modern:
                                    block_all = True
                                else:
                                    blocked_projects.add(original.get("project", state["workspace"]))
                                    blocked_workspaces.add(workspace_key(original.get("workspace", state["workspace"])))
                            else:
                                blocked_projects.add(journal["project"])
                                blocked_workspaces.add(journal["workspace"])
                            continue
                    try:
                        data = json.loads(task.read_text(encoding="utf-8"))
                        if ((cancelled / task.name).exists()
                                and not native_recovery(task, data, journal if (pending / task.name).exists() else {})):
                            finish(task, data, data.get("project"), data.get("workspace"),
                                   {"status": "cancelled", "exit_code": 1, "effects_unknown": False})
                            handled = True
                            continue
                        project, workspace, priority = validate(data, state["workspace"])
                    except (ValueError, TypeError) as exc:
                        finish(task, {}, None, None,
                               {"status": "rejected", "exit_code": 1, "report": str(exc)})
                        handled = True
                        continue
                    candidates.append((-priority, task.name, task, data, project, workspace))
            for _, _, task, data, project, workspace in sorted(candidates):
                with mutation_lock:
                    # The candidate snapshot is only for ordering. API edits/cancel may
                    # have won the lock since scanning; never dispatch that snapshot.
                    if task.name in active or (done / task.name).exists() or not task.exists():
                        continue
                    journal_path = pending / task.name
                    previous = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
                    current_data = json.loads(task.read_text(encoding="utf-8"))
                    recovering_native = native_recovery(task, current_data, previous)
                    if journal_path.exists() and not recovering_native and not (
                            modern and previous.get("status") in {"waiting_writer", "writer_attention", "waiting_quota"}
                            and previous.get("effects_unknown") is False
                            and not previous.get("effects_running")
                            and previous.get("appserver_exited") is True
                            and time.time() >= previous["next_retry_at"]):
                        continue
                    try:
                        data = json.loads(task.read_text(encoding="utf-8"))
                        if (cancelled / task.name).exists() and not recovering_native:
                            finish(task, data, data.get("project"), data.get("workspace"),
                                   {"status": "cancelled", "exit_code": 1, "effects_unknown": False})
                            handled = True
                            continue
                        project, workspace, priority = validate(data, state["workspace"])
                    except (ValueError, TypeError) as exc:
                        finish(task, {}, None, None,
                               {"status": "rejected", "exit_code": 1, "report": str(exc)})
                        handled = True
                        continue
                    if block_all or (root / "PAUSE").exists() or (root / "STOP").exists():
                        break
                    retrying_takeover = (previous.get("status") == "waiting_writer"
                                         and (projects.get(project, {}).get("native_submission") or {}).get("state")
                                         == "takeover_ready"
                                         and native_recovery(task, data, {**previous, "status": "running"}))
                    if recovering_native or retrying_takeover:
                        if other_recovery_blocker(task, project, workspace):
                            continue
                    elif project in blocked_projects or workspace in blocked_workspaces:
                        continue
                    if len(active) == 2:
                        break
                    if any(project == p or workspace == w for _, p, w in active.values()):
                        continue
                    with registry_lock:
                        aliases = [key for key, value in projects.items()
                                   if value.get("workspace") == workspace and key != project]
                        if modern and project not in projects and aliases and data.get("mode", "continue") == "continue":
                            finish(task, data, project, workspace, {"status": "rejected", "exit_code": 1,
                                   "report": "此工作區已綁定項目 " + aliases[0] + "；請選該項目，不會另建聊天"})
                            handled = True
                            continue
                        record = projects.setdefault(project, {})
                    bound = record.get("workspace", workspace_key(state["workspace"]) if record else workspace)
                    recovering = modern and data.get("mode") == "existing" and data.get("thread_id")
                    if bound != workspace or (record.get("status") == "creating" and not recovering):
                        finish(task, data, project, workspace, {"status": "rejected", "exit_code": 1,
                               "report": "Project workspace mismatch or unknown thread creation; reconcile manually"})
                        handled = True
                        continue
                    if modern and data.get("mode") == "new":
                        finish(task, data, project, workspace, {"status": "blocked", "exit_code": 1,
                               "reason": "desktop_owner_required", "effects_unknown": False,
                               "report": "橋開新聊天會鎖住桌面。本筆未派發；請先在桌面開聊天，再用接管模式。"})
                        handled = True
                        continue
                    requested = data.get("thread_id")
                    if ("adopted_project" in data and record.get("thread_id")
                            and record["thread_id"] != requested):
                        finish(task, data, project, workspace, {"status": "rejected", "exit_code": 1,
                               "report": "同名項目已有不同會話；未覆蓋綁定或派發"})
                        handled = True
                        continue
                    explicit_switch = data.get("mode") in {"existing", "new"}
                    if requested and record.get("thread_id") not in (None, requested) and not explicit_switch:
                        finish(task, data, project, workspace, {"status": "rejected", "exit_code": 1,
                               "report": "已有綁定會話；換聊天必須明確選 existing 模式"})
                        continue
                    journal_path = pending / task.name
                    previous = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
                    with registry_lock:
                        record["workspace"] = workspace
                        if requested and not modern:
                            if record.get("thread_id") and requested != record["thread_id"]:
                                record.setdefault("history", []).append({"thread_id": record["thread_id"], "time": now()})
                            record.update(thread_id=requested, status="ready")
                        if data.get("section_id"):
                            record["section_id"] = data["section_id"]
                        persist()
                    save(journal_path, {**previous, "status": "running", "stage": "task/claimed", "time": now(),
                         "retries": previous.get("retries", -1) + 1,
                         "writer_deadline": previous.get("writer_deadline", time.time() + data.get("timeout", 1800)),
                         "project": project, "workspace": workspace, "thread_id": requested or record.get("thread_id"),
                         "spec_sha256": digest(data["spec"])})
                    if modern:
                        event(task, "task/claimed", {"project": project, "workspace": workspace,
                                                   "effort": data.get("effort", "low")})
                    active[task.name] = (workers.submit(execute, task, data, project, workspace, record, recovering_native), project, workspace)
                    handled = True
            if on_scan is not None:
                on_scan()
            if not active:
                break
            time.sleep(.1 if modern else .05)
    if unresolved and not modern:
        raise RuntimeError("pending execution outcome unknown; reconcile manually, do not replay")
    return handled
