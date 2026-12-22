# muse-codex-bridge | Author: Gdi01d
"""Install the experimental Unix bridge as a per-user service."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
APP = "MuseCodexBridgeCommunity"
MODULES = ("chief_cat_doorbell", "doorbell_appserver", "doorbell_appserver_probe",
           "doorbell_context", "doorbell_desktop", "doorbell_queue_server",
           "doorbell_reports", "doorbell_rotation", "doorbell_scheduler",
           "doorbell_toast", "doorbell_window", "chief_cat_receiver")


def systemd_arg(value):
    if any(c in value for c in "\n\r"):
        raise ValueError("Service paths cannot contain line breaks")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def install(root, port, workspace, console_port):
    mac = sys.platform == "darwin"
    if not (mac or sys.platform.startswith("linux")):
        raise ValueError("Install.sh supports macOS and Linux only")
    if port == console_port:
        raise ValueError("API and console ports must differ")
    label = "com.muse.codex.bridge"
    unit = (Path.home() / "Library/LaunchAgents" / (label + ".plist") if mac else
            Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) /
            "systemd/user/muse-codex-bridge.service")
    if root.exists() or unit.exists():
        raise ValueError("Installation or service entry already exists; not overwritten")
    manager = shutil.which("launchctl" if mac else "systemctl")
    if not manager:
        raise ValueError("User service manager is not available")
    root.mkdir(mode=0o700, parents=True)
    app = root / "app"
    app.mkdir()
    for name in MODULES:
        shutil.copyfile(HERE / (name + ".py"), app / (name + ".py"))
    key = secrets.token_urlsafe(32)
    (root / "verifier.sha256").write_text(hashlib.sha256(key.encode()).hexdigest()+"\n")
    (root / "client-key.txt").write_text(key)
    (root / "installation.json").write_text(json.dumps({"port": port, "console_port": console_port,
                                                        "workspace": str(workspace)}))
    argv = [sys.executable, "-B", str(app / "doorbell_queue_server.py"),
            "--state-dir", str(root / "state"), "--workspace", str(workspace),
            "--port", str(port), "--console-port", str(console_port),
            "--auth-verifier-file", str(root / "verifier.sha256")]
    unit.parent.mkdir(parents=True, exist_ok=True)
    if mac:
        with unit.open("xb") as output:
            plistlib.dump({"Label": label, "ProgramArguments": argv, "RunAtLoad": True,
                           "KeepAlive": True}, output)
        subprocess.run([manager, "bootstrap", f"gui/{os.getuid()}", str(unit)], check=True)
    else:
        with unit.open("x", encoding="utf-8") as output:
            output.write("[Unit]\nDescription=Muse Codex Bridge\n[Service]\nExecStart=" +
                         " ".join(map(systemd_arg, argv)) +
                         "\nRestart=on-failure\n[Install]\nWantedBy=default.target\n")
        subprocess.run([manager, "--user", "daemon-reload"], check=True)
        subprocess.run([manager, "--user", "enable", "--now", unit.name], check=True)
    print(f"User service registered: {unit}")
    print(f"Console: http://127.0.0.1:{console_port}/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share" / APP)
    parser.add_argument("--port", type=int, choices=range(1024,65536), metavar="1024..65535", default=8766)
    parser.add_argument("--console-port", type=int, choices=range(1024,65536), metavar="1024..65535", default=18766)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        workspace = args.workspace.resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("Select an existing workspace directory")
        install(args.root.resolve(), args.port, workspace, args.console_port)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Bridge setup failed: {error}. If service activation failed, inspect the per-user service entry before retrying.\n")


if __name__ == "__main__":
    main()
