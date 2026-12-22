"""Durable /events receiver with optional explicit command notification (Python standard library only).

Run: python scripts/chief_cat_receiver.py run --url http://localhost:8765 \
        --state-dir ./receiver-state --key-env CHIEF_CAT_KEY
Only the named existing environment variable is read; no key files are used.

Committed batches/<start>-<end>.json are the ONLY cursor authority. Consumers
may ingest those immutable files, using event_id for their own idempotency.
Notifications are disabled unless --notify-command-json is explicitly supplied.
The command config is a JSON argv array; stdin receives the full result envelope.
Only an exact event_id/task_id JSON acknowledgement confirms delivery.
Unknown deliveries are never automatically retried. Claim states left by a crash
are also unknown and never resent; not_configured records do not replay when
configuration is later enabled. Result fetch failures are recorded without retry. This client never installs Chief Cat. Legacy events lacking
byte-offset event_id and cursor are deliberately rejected: guessing their byte
positions could skip events. Migration/reset requires an explicit operator plan.
source.json binds the state directory to one nonsecret canonical endpoint; put
no tokens anywhere in URLs. heartbeat.json is diagnostic only. The default
20 consecutive transient failures produce failed + nonzero exit: an external
supervisor/operator must restart it; arbitrarily long outages do not recover
automatically after this limit. SIGINT/SIGTERM interrupt backoff immediately;
an active HTTP poll can take up to the configured timeout to return. A leftover
writer.lock file is harmless: the OS releases its byte/flock lock on close or
process death; never unlink it.
"""

import argparse
import errno
from datetime import datetime, timezone, timedelta
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlencode, urlsplit


MAX_RESPONSE_BYTES = 8 * 1024 * 1024
BATCH_NAME = re.compile(r"(0|[1-9][0-9]*)-(0|[1-9][0-9]*)\.json\Z")


class ReceiverError(Exception):
    """Messages are fixed codes: never include headers, keys or response bodies."""


class ProtocolError(ReceiverError):
    pass


class StateError(ReceiverError):
    pass


class AlreadyRunning(ReceiverError):
    pass


class AuthenticationError(ReceiverError):
    pass


class CursorError(ReceiverError):
    pass


class RetryableError(ReceiverError):
    pass


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def fsync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_json(path, value):
    """A successful return includes the POSIX directory durability barrier."""
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fsync_directory(path.parent)
    finally:
        # Only our own uncommitted temporary file is removed; crash leftovers
        # from previous processes are ignored, never promoted into batches.
        temporary.unlink(missing_ok=True)


class StateLock:
    def __init__(self, root):
        self.root = Path(root)
        self.stream = None

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.root / "writer.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.stream = os.fdopen(fd, "r+b", buffering=0)
        try:
            if os.fstat(fd).st_size == 0:
                self.stream.write(b"\0")
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.stream.close()
            self.stream = None
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise AlreadyRunning("state_locked") from None
            raise
        return self

    def __exit__(self, *_):
        # Closing the descriptor releases the OS lock even after exceptions.
        self.stream.close()
        self.stream = None


def decode_json(raw):
    def no_constant(_):
        raise ValueError("nonfinite_number")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    try:
        return json.loads(raw, parse_constant=no_constant, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError, RecursionError):
        raise ProtocolError("invalid_json") from None


def validate_response(value, start):
    if not isinstance(value, dict) or not isinstance(value.get("events"), list):
        raise ProtocolError("invalid_events_response")
    end = value.get("cursor")
    if type(end) is not int or end < start:
        raise ProtocolError("invalid_response_cursor")
    position = start
    for event in value["events"]:
        if not isinstance(event, dict) or not {"task_id", "kind", "time", "data"} <= event.keys():
            raise ProtocolError("invalid_event_fields")
        if not (event["task_id"] is None or isinstance(event["task_id"], str)):
            raise ProtocolError("invalid_task_id")
        if not isinstance(event["kind"], str) or not event["kind"] or not isinstance(event["time"], str):
            raise ProtocolError("invalid_event_fields")
        if "event_id" not in event or "cursor" not in event:
            raise ProtocolError("legacy_events_unsupported")
        if event["event_id"] != str(position) or not isinstance(event["event_id"], str):
            raise ProtocolError("noncontiguous_event_id")
        following = event["cursor"]
        if type(following) is not int or following <= position:
            raise ProtocolError("invalid_event_cursor")
        position = following
    if position != end:
        raise ProtocolError("response_cursor_mismatch")
    return value["events"], end


class BatchStore:
    """Single-writer store; callers must hold StateLock while using commit()."""

    def __init__(self, root):
        self.root = Path(root)
        self.batches = self.root / "batches"
        self.batches.mkdir(exist_ok=True)
        fsync_directory(self.root)
        self.cursor = 0
        files = []
        for path in self.batches.glob("*.json"):
            match = BATCH_NAME.fullmatch(path.name)
            if not match:
                raise StateError("invalid_batch_filename")
            files.append((int(match[1]), int(match[2]), path))
        for start, end, path in sorted(files):
            if start != self.cursor or end <= start:
                raise StateError("batch_gap_or_overlap")
            batch = self._read(path)
            if batch.get("start") != start or batch.get("end") != end:
                raise StateError("batch_filename_mismatch")
            try:
                validate_response({"events": batch.get("events"), "cursor": end}, start)
            except ProtocolError:
                raise StateError("invalid_committed_batch") from None
            self.cursor = end
        # Also seal a visible rename left by a process killed before dir fsync.
        fsync_directory(self.batches)

    @staticmethod
    def _read(path):
        try:
            value = decode_json(path.read_bytes())
        except ProtocolError:
            raise StateError("invalid_committed_json") from None
        if not isinstance(value, dict) or type(value.get("start")) is not int or type(value.get("end")) is not int:
            raise StateError("invalid_committed_batch")
        return value

    def commit(self, start, response):
        events, end = validate_response(response, start)
        batch = {"start": start, "end": end, "events": events}
        path = self.batches / f"{start}-{end}.json"
        if start != self.cursor:
            if end <= self.cursor and events and path.exists() and self._read(path) == batch:
                return self.cursor  # Exact replay of a previously committed batch.
            raise StateError("unexpected_batch_start")
        if not events:
            return self.cursor
        if path.exists():
            # Includes retry after replace succeeded but directory fsync failed.
            if self._read(path) != batch:
                raise StateError("conflicting_batch")
            fsync_directory(self.batches)
        else:
            atomic_json(path, batch)
        self.cursor = end  # Never advance before the durability barrier.
        return self.cursor


class Receiver:
    def __init__(self, url, state_dir, key, *, wait=25, timeout=35, max_retries=20, stop=None,
                 notify_command_json=None, notify_timeout=30):
        if any(ord(character) < 32 or ord(character) == 127 for character in url):
            raise ReceiverError("invalid_url")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise ReceiverError("invalid_url") from None
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ReceiverError("invalid_url")
        if (not math.isfinite(wait) or not 0 < wait <= 25 or not math.isfinite(timeout)
                or timeout <= wait or type(max_retries) is not int or max_retries < 1):
            raise ReceiverError("invalid_poll_settings")
        if not key or not key.isascii() or any(not 33 <= ord(character) <= 126 for character in key):
            raise ReceiverError("invalid_key_environment_value")
        self.host, self.port, self.scheme = parsed.hostname, port, parsed.scheme
        self.path = parsed.path.rstrip("/")
        if not self.path.endswith("/events"):
            self.path += "/events"
        canonical_host = "[" + self.host + "]" if ":" in self.host else self.host
        canonical_port = self.port if self.port is not None else (443 if self.scheme == "https" else 80)
        self.source = {"version": 1, "url": f"{self.scheme}://{canonical_host}:{canonical_port}{self.path}"}
        self.root = Path(state_dir)
        self.key, self.wait, self.timeout = key, wait, timeout
        if not math.isfinite(notify_timeout) or not 0 < notify_timeout <= 300:
            raise ReceiverError("invalid_notify_timeout")
        self.notify_timeout = notify_timeout
        self.notify_argv = None
        if notify_command_json is not None:
            try:
                argv = decode_json(Path(notify_command_json).read_bytes())
            except (OSError, ProtocolError):
                raise ReceiverError("invalid_notify_command_config") from None
            if (not isinstance(argv, list) or not argv
                    or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
                    or not argv[0]):
                raise ReceiverError("invalid_notify_command_config")
            self.notify_argv = argv
        self.max_retries = max_retries
        self.stop = stop if stop is not None else threading.Event()
        self.store = None
        self.status = {"state": "starting", "received_at": None, "last_error": None,
                       "next_retry": None, "backoff": 0, "cursor": None, "pid": os.getpid()}

    def bind_source(self):
        path = self.root / "source.json"
        if path.exists():
            try:
                saved = decode_json(path.read_bytes())
            except ProtocolError:
                raise StateError("invalid_source_binding") from None
            if saved != self.source:
                raise StateError("state_source_mismatch")
        else:
            if any((self.root / "batches").glob("*.json")):
                raise StateError("source_missing_for_committed_batches")
            atomic_json(path, self.source)

    def poll(self, cursor):
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        connection = cls(self.host, self.port, timeout=self.timeout)
        try:
            connection.request("GET", self.path + "?" + urlencode({"cursor": cursor, "wait": self.wait}),
                               headers={"Authorization": "Bearer " + self.key, "Accept": "application/json"})
            response = connection.getresponse()
            if response.status in (401, 403):
                raise AuthenticationError("http_" + str(response.status))
            if response.status == 400:
                raise CursorError("http_400_cursor_rejected")
            if 500 <= response.status <= 599:
                raise RetryableError("http_" + str(response.status))
            if response.status != 200:
                raise ProtocolError("unexpected_http_" + str(response.status))
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ProtocolError("response_too_large")
            if not raw or (response.length is not None and response.length > 0):
                raise RetryableError("transport_EOF")
            value = decode_json(raw)
            validate_response(value, cursor)
            return value
        except (http.client.RemoteDisconnected, http.client.IncompleteRead, OSError) as exc:
            raise RetryableError("transport_" + type(exc).__name__) from None
        except UnicodeError:
            raise ProtocolError("invalid_http_encoding") from None
        except http.client.HTTPException:
            raise ProtocolError("invalid_http_response") from None
        finally:
            connection.close()

    def fetch_result(self, task_id):
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        connection = cls(self.host, self.port, timeout=self.timeout)
        try:
            path = self.path[:-len("/events")] + "/results?" + urlencode({"task_id": task_id})
            connection.request("GET", path, headers={"Authorization": "Bearer " + self.key,
                                                      "Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ProtocolError("result_http_error")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES or (response.length is not None and response.length > 0):
                raise ProtocolError("invalid_result_response")
            value = decode_json(raw)
            items = value.get("results") if isinstance(value, dict) else None
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                raise ProtocolError("invalid_result_response")
            result = items[0]
            if (result.get("file") != task_id or not isinstance(result.get("report"), str)
                    or not result["report"].strip()
                    or result.get("status") not in {"done", "completed", "failed", "cancelled", "attention"}):
                raise ProtocolError("invalid_result_identity_or_report")
            return result
        except (http.client.HTTPException, OSError, UnicodeError):
            raise ProtocolError("result_transport_error") from None
        finally:
            connection.close()

    def notify_events(self, events):
        # Caller holds StateLock. Every claim is durable BEFORE fetch/spawn. A
        # surviving claim is an unknown outcome, never permission to resend.
        directory = self.root / "notifications"
        directory.mkdir(exist_ok=True)
        fsync_directory(self.root)
        for event in events:
            if event["kind"] not in {"task/completed", "task/report_recovered"}:
                continue
            event_id, task_id = event["event_id"], event["task_id"]
            path = directory / (event_id + ".json")
            if path.exists():
                continue
            record = {"event_id": event_id, "task_id": task_id, "time": utcnow()}
            if self.notify_argv is None:
                atomic_json(path, {**record, "state": "not_configured"})
                continue
            atomic_json(path, {**record, "state": "claimed"})
            if not isinstance(task_id, str) or not task_id:
                atomic_json(path, {**record, "state": "result_unavailable"})
                continue
            try:
                result = self.fetch_result(task_id)
            except ReceiverError:
                atomic_json(path, {**record, "state": "result_unavailable"})
                continue
            if result["status"] == "attention":
                atomic_json(path, {**record, "state": "attention"})
                continue
            envelope = {"event_id": event_id, "task_id": task_id,
                        "report": result["report"], "result": result}
            atomic_json(path, {**record, "state": "unknown"})
            state = "unknown"
            try:
                completed = subprocess.run(self.notify_argv, shell=False,
                    input=json.dumps(envelope, ensure_ascii=True), encoding="utf-8",
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=self.notify_timeout)
                if completed.returncode == 0:
                    ack = decode_json(completed.stdout)
                    if (isinstance(ack, dict) and ack.get("event_id") == event_id
                            and ack.get("task_id") == task_id):
                        state = "confirmed"
            except (OSError, subprocess.TimeoutExpired, ProtocolError, UnicodeError):
                pass
            atomic_json(path, {**record, "state": state})

    def recover_notifications(self):
        for path in sorted(self.store.batches.glob("*.json"), key=lambda p: int(p.stem.split("-")[0])):
            self.notify_events(self.store._read(path)["events"])

    def _status(self, state, **fields):
        self.status.update(state=state, time=utcnow(), cursor=self.store.cursor if self.store else None, **fields)
        atomic_json(self.root / "heartbeat.json", self.status)

    def run(self, *, once=False):
        with StateLock(self.root):
            try:
                self.bind_source()
                self.store = BatchStore(self.root)
                self._status("running", notification="configured" if self.notify_argv else "not_configured")
                self.recover_notifications()
                failures = 0
                while not self.stop.is_set():
                    started = time.monotonic()
                    try:
                        response = self.poll(self.store.cursor)
                    except RetryableError as exc:
                        failures += 1
                        if failures >= self.max_retries:
                            raise ReceiverError("retry_limit_" + str(exc)) from None
                        backoff = min(2.0, 0.25 * (2 ** min(failures - 1, 4)))
                        self._status("retrying", last_error=str(exc), backoff=backoff,
                                     next_retry=(datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat())
                        self.stop.wait(backoff)
                        continue
                    self.status["received_at"] = utcnow()
                    self.store.commit(self.store.cursor, response)
                    self.notify_events(response["events"])
                    failures = 0
                    self._status("running", last_error=None, next_retry=None, backoff=0)
                    if once:
                        break
                    if not response["events"]:
                        # Broken/old servers may return empty immediately despite wait.
                        self.stop.wait(max(0, 0.25 - (time.monotonic() - started)))
                self._status("stopped", next_retry=None, backoff=0)
                return 0
            except (ReceiverError, OSError) as exc:
                code = str(exc) if isinstance(exc, ReceiverError) else "storage_" + type(exc).__name__
                state = "blocked" if isinstance(exc, (ProtocolError, CursorError, AuthenticationError, StateError)) else "failed"
                try:
                    self._status(state, last_error=code, next_retry=None, backoff=0)
                except OSError:
                    print("receiver: heartbeat_write_failed", file=sys.stderr)
                if isinstance(exc, ReceiverError):
                    raise
                raise ReceiverError(code) from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--url", required=True, help="HTTP(S) base URL or /events URL; no credentials/query")
    run.add_argument("--state-dir", required=True, type=Path)
    run.add_argument("--key-env", required=True, help="Name of an existing environment variable, never a key value")
    run.add_argument("--wait", type=float, default=25)
    run.add_argument("--timeout", type=float, default=35)
    run.add_argument("--max-retries", type=int, default=20, help="Maximum consecutive transient failures")
    run.add_argument("--notify-command-json", type=Path, help="Explicit JSON argv array file; disabled by default")
    run.add_argument("--notify-timeout", type=float, default=30)
    run.add_argument("--once", action="store_true", help="Exit after one validated and committed poll")
    args = parser.parse_args(argv)
    try:
        key = os.environ.get(args.key_env)
        if key is None:
            raise ReceiverError("key_environment_missing")
        receiver = Receiver(args.url, args.state_dir, key, wait=args.wait, timeout=args.timeout,
                            max_retries=args.max_retries, notify_command_json=args.notify_command_json,
                            notify_timeout=args.notify_timeout)
        def stop_handler(*_):
            receiver.stop.set()
        signal.signal(signal.SIGINT, stop_handler)
        signal.signal(signal.SIGTERM, stop_handler)
        return receiver.run(once=args.once)
    except (ReceiverError, OSError) as exc:
        code = str(exc) if isinstance(exc, ReceiverError) else "storage_" + type(exc).__name__
        print("receiver: " + code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
