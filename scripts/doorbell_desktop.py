"""Desktop tools MCP transport; uses the official launcher, never reads a token value.

Requires the caller's existing desktop environment and thread metadata. This is
not a daemon credential bootstrap and does not discover or bypass private pipes.
"""
import json
import os
import shutil
from pathlib import Path
from doorbell_appserver import Client


def record_connection(root, operation):
    from tempfile import NamedTemporaryFile
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as temp:
            json.dump({"operation": operation}, temp)
        os.replace(temp.name, root / "desktop-connection.json")
    except OSError:
        if "temp" in locals():
            Path(temp.name).unlink(missing_ok=True)


def connection_status(root):
    """Report the latest observed receipt, not a live connectivity probe."""
    sources = {"dispatch": "派活", "correction": "矯正", "new": "開新對話"}
    operation = None
    try:
        operation = json.loads((root / "desktop-connection.json").read_text(encoding="utf-8")).get("operation")
    except (OSError, ValueError, AttributeError):
        pass
    if operation not in sources:
        try:
            projects = json.loads((root / "appserver-projects.json").read_text(encoding="utf-8"))
            if any((project.get("native_submission") or {}).get("turn_id") for project in projects.values()):
                operation = "dispatch"
        except (OSError, ValueError, AttributeError):
            pass
    has_context = bool(os.environ.get("CODEX_THREAD_ID") and os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"))
    if operation in sources:
        return {"state": "verified_connected", "verified_connected": True,
                "desktop_session_context": has_context,
                "reason": (f"已收到桌面{sources[operation]}回執；不是即時連線檢查" if has_context else
                           f"曾收到桌面{sources[operation]}回執；這次啟動未取得桌面授權，不能代開對話或矯正") }
    if not os.environ.get("CODEX_THREAD_ID") or not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"):
        return {"state": "missing_desktop_context", "verified_connected": False,
                "desktop_session_context": False,
                "reason": "橋已啟動，但這次未取得 Codex 桌面授權。要派活，先手動開啟 Codex 對話；代開對話和橋接矯正暫不可用。"}
    config = root / "desktop-tools.json"
    try:
        if not config.is_file():
            return {"state": "missing_launcher_config", "verified_connected": False,
                    "reason": "尚未設定桌面工具啟動程式"}
        value = json.loads(config.read_text(encoding="utf-8"))
        server = value.get("server") if isinstance(value, dict) else None
        if not isinstance(server, str) or not Path(server).is_absolute() or not Path(server).is_file():
            raise ValueError("invalid launcher")
    except (OSError, ValueError):
        return {"state": "invalid_launcher_config", "verified_connected": False,
                "reason": "桌面工具設定無法讀取，或啟動程式不存在"}
    if not shutil.which("node"):
        return {"state": "missing_node", "verified_connected": False, "reason": "找不到 Node"}
    return {"state": "not_probed", "verified_connected": False,
            "reason": "啟動條件具備；尚未驗證桌面是否接受呼叫"}


class DesktopCreateError(RuntimeError):
    """A safe, normalized reason from the desktop create tool."""


class DesktopClient(Client):
    def send(self, value):
        super().send({"jsonrpc": "2.0", **value})


def call_tool(server, name, arguments, *, timeout=20):
    if name not in {"read_thread", "send_message_to_thread", "create_thread"}:
        raise ValueError("未允許的桌面工具")
    caller = os.environ.get("CODEX_THREAD_ID")
    if not caller or not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"):
        if name == "create_thread":
            raise DesktopCreateError("desktop_connection_missing")
        raise RuntimeError("目前程序沒有桌面提供的工具連線；未送出")
    node = shutil.which("node")
    if not node or not Path(server).is_file():
        if name == "create_thread":
            raise DesktopCreateError("desktop_tool_or_node_missing")
        raise RuntimeError("桌面官方工具程式或 Node 不存在；未送出")
    client = DesktopClient([node, str(server)], timeout)
    try:
        client.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "muse-codex-bridge", "version": "0.1"}})
        client.send({"method": "notifications/initialized"})
        result = client.request("tools/call", {"name": name, "arguments": arguments,
                                "_meta": {"openai/threadId": caller}})
        if result.get("isError"):
            if name == "create_thread":
                # Classify tool output without persisting raw text (it can echo inputs).
                detail = " ".join(str(i.get("text", "")) for i in result.get("content", [])
                                  if i.get("type") == "text").lower()
                if "project" in detail and any(term in detail for term in
                                               ("not found", "unknown project", "no project")):
                    raise DesktopCreateError("project_not_found")
                if "permission" in detail or "unauthorized" in detail:
                    raise DesktopCreateError("permission_denied")
                if "invalid" in detail:
                    raise DesktopCreateError("invalid_arguments")
                raise DesktopCreateError("tool_rejected")
            raise RuntimeError("桌面工具拒絕請求；未確認送達")
        return result
    finally:
        client.close()

def tool_json(server, name, arguments):
    result = call_tool(server, name, arguments)
    return json.loads("".join(item["text"] for item in result.get("content", [])
                              if item.get("type") == "text"))


def correct_running_turn(server, thread_id, turn_id, correction_id, text):
    """Verify the original turn before sending; classify the desktop receipt."""
    try:
        snapshot = tool_json(server, "read_thread", {"threadId": thread_id,
                             "itemLimit": 80, "includeOutputs": False})
        active = any(t.get("id") == turn_id and t.get("status") == "inProgress"
                     for t in snapshot.get("turns", []))
    except (RuntimeError, OSError, ValueError, AttributeError):
        return {"state": "not_sent", "reason": "送前無法核對桌面回合；未送出", "model_ack": False}
    if not active:
        return {"state": "not_sent", "reason": "送前未查到指定執行中回合；未送出", "model_ack": False}
    receipt = tool_json(server, "send_message_to_thread", {"threadId": thread_id,
        "prompt": f"Chief Cat 矯正 correction_id={correction_id}。主人輸入優先，不重做已完成副作用。"
                  f"若採納，請先用一條獨立助理訊息只寫 ACK:{correction_id}，再按新方向工作。新方向：\n{text}"})
    actual = receipt.get("turnId")
    if not isinstance(actual, str) or not actual.strip():
        return {"state": "delivery_unknown", "model_ack": False}
    same_turn = actual == turn_id
    return {"state": "sent_unconfirmed" if same_turn else "different_turn_unconfirmed",
            "receipt_turn_id": actual, "same_turn": same_turn, "model_ack": False}


def correction_ack(server, thread_id, turn_id, correction_id):
    snapshot = tool_json(server, "read_thread", {"threadId": thread_id,
                         "itemLimit": 80, "includeOutputs": False})
    turn = next((t for t in snapshot.get("turns", []) if t.get("id") == turn_id), None)
    if not turn:
        return False
    return any(item.get("type") == "agentMessage" and
               item.get("text", "").strip() == f"ACK:{correction_id}"
               for item in turn.get("items", []))
