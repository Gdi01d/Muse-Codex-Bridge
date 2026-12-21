"""Local scheduler: two slots, project/workspace exclusion, durable cancellation."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import threading
import time

from chief_cat_doorbell import digest, now, save
from doorbell_appserver import CancelledError, Client, dispatch


def workspace_key(value):
    return os.path.normcase(str(Path(value).resolve()))


def validate(data, default_workspace):
    project = data.get("project", default_workspace)
    workspace = data.get("workspace", default_workspace)
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project must be a nonempty string")
    if not isinstance(data.get("spec"), str) or not data["spec"].strip():
        raise ValueError("spec must be a nonempty string")
    if not isinstance(workspace, str) or not Path(workspace).is_absolute() or not Path(workspace).is_dir():
        raise ValueError("workspace must be an existing absolute directory")
    priority = data.get("priority", 0)
    if type(priority) is not int or not -100 <= priority <= 100:
        raise ValueError("priority must be an integer from -100 to 100")
    return project, workspace_key(workspace), priority


def drain(state, path):
    """Caller owns queue.lock. Rescan while workers run; never replay pending work."""
    root = path.parent
    queue = root / "local-queue"
    if not queue.exists():
        return False
    done, pending, cancelled = (root / name for name in
                                ("local-done", "local-pending", "local-cancel"))
    for directory in (done, pending, cancelled):
        directory.mkdir(exist_ok=True)
    projects_path = root / "appserver-projects.json"
    projects = json.loads(projects_path.read_text(encoding="utf-8")) if projects_path.exists() else {}
    # Serialize project-registry snapshots and atomic replacements across workers.
    registry_lock = threading.Lock()

    def persist():
        with registry_lock:
            save(projects_path, {p: dict(r) for p, r in projects.items()})

    def finish(task, data, project, workspace, result):
        save(done / task.name, {"title": data.get("title", ""), "project": project,
             "workspace": workspace, "completed_at": now(), **result})
        save(pending / task.name, {"status": result["status"],
                                   "thread_id": result.get("thread_id")})
        task.unlink()

    def execute(task, data, project, workspace, record):
        client = None
        result = None
        try:
            if (cancelled / task.name).exists():
                raise CancelledError("cancelled before dispatch")
            executable = shutil.which("codex.cmd" if os.name == "nt" else "codex")
            if not executable:
                raise RuntimeError("codex unavailable; reconcile manually")
            client = Client([executable, "app-server", "--stdio"], 1800, workspace)
            client.cancel_check = lambda: (cancelled / task.name).exists()
            result = dispatch(client, workspace, project, data["spec"], record, persist)
            result["status"] = "done" if result["exit_code"] == 0 else "failed"
        except CancelledError:
            result = {"status": "cancelled", "exit_code": 1,
                      "effects_unknown": client is not None,
                      "report": "Cancelled; any effects already produced are not rolled back."}
        except Exception as exc:
            result = {"status": "failed", "exit_code": 1, "effects_unknown": client is not None,
                      "report": f"Execution failed: {type(exc).__name__}: {exc}"}
        finally:
            if client is not None:
                # Do not release directory exclusion until the child process has exited.
                client.close()
        result["appserver_exited"] = True
        finish(task, data, project, workspace, result)

    active = {}
    handled = False
    unresolved = False
    with ThreadPoolExecutor(max_workers=2) as workers:
        while True:
            for name, (future, _, _) in list(active.items()):
                if future.done():
                    future.result()  # Persistence/cleanup failures must not be hidden.
                    del active[name]
            candidates = []
            blocked_projects, blocked_workspaces = set(), set()
            block_all = False
            for task in sorted(queue.glob("*.json")):
                if task.name in active:
                    continue
                if (done / task.name).exists():
                    task.unlink()
                    handled = True
                    continue
                if (pending / task.name).exists():
                    unresolved = True
                    journal = json.loads((pending / task.name).read_text(encoding="utf-8"))
                    if not journal.get("project") or not journal.get("workspace"):
                        block_all = True
                    else:
                        blocked_projects.add(journal["project"])
                        blocked_workspaces.add(workspace_key(journal["workspace"]))
                    continue  # Unknown effects: never delete the journal or replay.
                data = json.loads(task.read_text(encoding="utf-8"))
                if (cancelled / task.name).exists():
                    finish(task, data, data.get("project"), data.get("workspace"),
                           {"status": "cancelled", "exit_code": 1, "effects_unknown": False})
                    handled = True
                    continue
                try:
                    project, workspace, priority = validate(data, state["workspace"])
                except ValueError as exc:
                    finish(task, data, data.get("project"), data.get("workspace"),
                           {"status": "rejected", "exit_code": 1, "report": str(exc)})
                    handled = True
                    continue
                candidates.append((-priority, task.name, task, data, project, workspace))
            for _, _, task, data, project, workspace in sorted(candidates):
                if block_all:
                    break
                if project in blocked_projects or workspace in blocked_workspaces:
                    continue
                if len(active) == 2:
                    break
                if any(project == p or workspace == w for _, p, w in active.values()):
                    continue
                with registry_lock:
                    record = projects.setdefault(project, {})
                bound = record.get("workspace", workspace_key(state["workspace"]) if record else workspace)
                if bound != workspace or record.get("status") == "creating":
                    finish(task, data, project, workspace, {"status": "rejected", "exit_code": 1,
                           "report": "Project workspace mismatch or unknown thread creation; reconcile manually"})
                    handled = True
                    continue
                with registry_lock:
                    record["workspace"] = workspace
                    if data.get("thread_id"):
                        record.update(thread_id=data["thread_id"], status="ready")
                    save(projects_path, {p: dict(r) for p, r in projects.items()})
                save(pending / task.name, {"status": "pending", "time": now(), "retries": 0,
                     "project": project, "workspace": workspace, "spec_sha256": digest(data["spec"])})
                active[task.name] = (workers.submit(execute, task, data, project, workspace, record),
                                     project, workspace)
                handled = True
            if not active:
                break
            time.sleep(0.05)
    if unresolved:
        raise RuntimeError("pending execution outcome unknown; reconcile manually, do not replay")
    return handled
