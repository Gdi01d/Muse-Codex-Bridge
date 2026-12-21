"""Resident loop for chief_cat_doorbell.py. Standard library only.

Polls once per interval by invoking the bounded doorbell with --run --polls 1.
Stops (does not retry) on any error that needs manual reconciliation, so an
unknown execution/comment outcome is never blindly replayed. Transient
failures back off and retry. Create <state-dir>/STOP to stop cleanly.
"""
import argparse
import datetime as dt
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
DOORBELL = HERE / "chief_cat_doorbell.py"
STOP_MARKERS = ("reconcile", "unknown", "changed; reconcile", "must not be overwritten",
                "does not belong", "another doorbell owns")


def should_stop(output):
    text = (output or "").lower()
    return any(marker in text for marker in STOP_MARKERS)


def log(state_dir, message):
    line = f"{dt.datetime.now(dt.timezone.utc).isoformat()} {message}\n"
    with (state_dir / "resident.log").open("a", encoding="utf-8") as fh:
        fh.write(line)
    print(line, end="", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--backoff", type=int, default=30)
    parser.add_argument("--once", action="store_true", help="single poll, for tests")
    args = parser.parse_args(argv)
    if not 10 <= args.interval <= 3600 or not 10 <= args.backoff <= 3600:
        parser.error("interval/backoff must be 10..3600 seconds")
    state_dir = args.state_dir.resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    if not (state_dir / "state.json").exists():
        print("state.json missing; run install_doorbell.ps1 first", file=sys.stderr)
        return 2
    while True:
        if (state_dir / "STOP").exists():
            log(state_dir, "STOP file found; resident loop exiting")
            return 0
        # Self-update: owner never has to pull manually.
        try:
            update = subprocess.run(["git", "pull", "--ff-only"], cwd=HERE.parent,
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            log(state_dir, f"self-update git pull --ff-only exit={update.returncode}")
        except (OSError, subprocess.TimeoutExpired):
            log(state_dir, "self-update unavailable; using current local scripts")
        result = subprocess.run(
            [sys.executable, str(DOORBELL), "--state-dir", str(state_dir),
             "--run", "--polls", "1"],
            text=True, encoding="utf-8", errors="replace",
            capture_output=True, stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        output = (result.stdout + result.stderr).strip()
        if result.returncode == 0:
            if output and "No pending task" not in output:
                log(state_dir, output.replace("\n", " | "))
            wait = args.interval
        elif "another doorbell owns this queue" in output.lower():
            log(state_dir, "queue currently owned by active worker; waiting without interruption")
            wait = args.backoff
        elif should_stop(output):
            log(state_dir, f"STOPPING for manual reconciliation: {output}")
            return 1
        else:
            log(state_dir, f"transient failure (exit {result.returncode}): {output}")
            wait = args.backoff
        if args.once:
            return result.returncode
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
