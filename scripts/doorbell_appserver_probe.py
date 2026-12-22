"""One-shot app-server visibility probe; Python standard library only."""
import argparse
import json
import os
import queue
import shutil
import subprocess
import threading
import time

from pathlib import Path
CWD = str(Path.cwd())
NAME = "[ChiefCat] 可見性探針"


from doorbell_appserver import Client


def run(client, result):
    client.request("initialize", {"clientInfo": {
        "name": "chiefcat_visibility_probe", "version": "1.0.0"}})
    client.send({"method": "initialized", "params": {}})
    started = client.request("thread/start", {"cwd": CWD, "model": "gpt-6.2-sol",
                            "config": {"model_reasoning_effort": "low"},
                            "ephemeral": False})
    thread_id = started["thread"]["id"]
    result["thread_id"] = thread_id
    client.request("thread/name/set", {"threadId": thread_id, "name": NAME})
    turn = client.request("turn/start", {"threadId": thread_id,
                          "model": "gpt-6.2-sol", "effort": "low",
                          "input": [{"type": "text", "text":
                          "只回覆：ChiefCat 唯讀探針你好。不要使用工具、讀取檔案、委派或修改任何資料。"}]})
    turn_id = turn["turn"]["id"]
    result["turn_id"] = turn_id
    messages = []
    while True:
        event = client.notification()
        params = event.get("params", {})
        if params.get("threadId") != thread_id or params.get("turnId", turn_id) != turn_id:
            continue
        if event.get("method") == "item/completed":
            item = params["item"]
            if item.get("type") == "agentMessage":
                messages.append(item["text"])
        if event.get("method") == "turn/completed" and params["turn"]["id"] == turn_id:
            result["turn_status"] = params["turn"]["status"]
            break
    result["agent_messages"] = messages
    cursor = None
    while True:
        page = client.request("thread/list", {"cwd": CWD, "limit": 100,
                              "sourceKinds": ["cli", "vscode", "exec", "appServer", "unknown"], "cursor": cursor})
        if any(t["id"] == thread_id for t in page["data"]):
            result["listed"] = True
            break
        cursor = page.get("nextCursor")
        if not cursor:
            result["listed"] = False
            break
    return result["turn_status"] == "completed" and bool(messages) and result["listed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    if not 0 < args.timeout <= 600:
        parser.error("--timeout must be greater than 0 and at most 600 seconds")
    result = {"thread_id": None, "ok": False}
    client = None
    try:
        executable = shutil.which("codex.cmd" if os.name == "nt" else "codex")
        if not executable:
            raise RuntimeError("codex executable not found")
        client = Client([executable, "app-server", "--stdio"], args.timeout)
        result["ok"] = run(client, result)
    except (OSError, RuntimeError, TimeoutError) as error:
        result["error"] = "timeout" if isinstance(error, TimeoutError) else "probe_failed"
    finally:
        if client:
            client.close()
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
