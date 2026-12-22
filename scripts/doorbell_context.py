"""Persistent per-thread counts; observe requires independently confirmed completion.

No service integration or event inference lives here. Outbox records are advisory,
not evidence of delivery. A single claim serializes settings and thread updates.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

MAX_COUNT = 1_000_000
MAX_EVENTS = 100_000
DEFAULTS = {"enabled": True, "interval": 5, "strong_at": 10,
            "counting_mode": "auto", "thresholds": None}


def _integer(value, name, minimum=0):
    if type(value) is not int or not minimum <= value <= MAX_COUNT:
        raise ValueError(f"{name} must be an integer in [{minimum}, {MAX_COUNT}]")
    return value


def _key(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ValueError("identifier must contain 1..1024 characters")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _settings(value):
    if not isinstance(value, dict) or value.keys() - DEFAULTS.keys():
        raise ValueError("unknown settings")
    result = {**DEFAULTS, **value}
    if type(result["enabled"]) is not bool:
        raise ValueError("enabled must be boolean")
    _integer(result["interval"], "interval", 1)
    _integer(result["strong_at"], "strong_at", 1)
    if result["counting_mode"] not in ("auto", "manual"):
        raise ValueError("counting_mode must be auto or manual")
    thresholds = result["thresholds"]
    if thresholds is not None:
        if not isinstance(thresholds, list) or len(thresholds) > 1000:
            raise ValueError("thresholds must be an array of at most 1000 integers")
        for number in thresholds:
            _integer(number, "threshold", 1)
        if thresholds != sorted(set(thresholds)):
            raise ValueError("thresholds must be strictly increasing")
    return result


@contextmanager
def _claim(root):
    directory = Path(root) / "context-counts"
    directory.mkdir(parents=True, exist_ok=True)
    from chief_cat_doorbell import claim
    deadline = time.monotonic() + 5
    while True:
        lock = claim(directory / "mutation.claim")
        try:
            lock.__enter__()
            break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise TimeoutError("context claim busy") from None
            time.sleep(0.01)
    try:
        yield directory
    finally:
        lock.__exit__(None, None, None)


def _read(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _load(directory, key):
    settings = _settings(_read(directory / "settings.json", {}))
    # The per-thread outbox is also the atomic counter/event ledger.
    path = directory / (key + ".outbox.json")
    state = _read(path, {"known_total": False, "observed": 0, "count": 0,
                         "events": [], "reminders": [], "notified": []})
    return settings, path, state


def _view(settings, state):
    return {"settings": settings, **{key: state[key] for key in
            ("known_total", "observed", "count", "reminders")},
            "count_basis": "calibrated_total" if state["known_total"] else "observed_since"}


def snapshot(root, thread_id):
    key = _key(thread_id)
    with _claim(root) as directory:
        settings, _, state = _load(directory, key)
        return _view(settings, state)


def settings_snapshot(root):
    with _claim(root) as directory:
        return {"settings": _settings(_read(directory / "settings.json", {}))}


def configure(root, settings):
    _settings(settings)  # Validate before touching runtime files.
    with _claim(root) as directory:
        path = directory / "settings.json"
        result = _settings({**_read(path, DEFAULTS), **settings})
        _write(path, result)
        return {"settings": result}


def calibrate(root, thread_id, count):
    key = _key(thread_id)
    _integer(count, "count")
    with _claim(root) as directory:
        settings, path, state = _load(directory, key)
        state.update(known_total=True, count=count)
        _write(path, state)
        return _view(settings, state)


def observe(root, thread_id, event_id):
    """Record only a main-agent independently confirmed compaction completed.

    Manual mode consumes/deduplicates event IDs without changing the counter.
    Disabled reminders do not disable counting and are not replayed later.
    """
    key, event = _key(thread_id), _key(event_id)
    with _claim(root) as directory:
        settings, path, state = _load(directory, key)
        if event in state["events"]:
            return {**_view(settings, state), "duplicate": True}
        if len(state["events"]) >= MAX_EVENTS:
            raise ValueError("event ledger full; explicit maintenance required")
        if settings["counting_mode"] == "auto":
            previous = state["count"]
            _integer(previous + 1, "count")
            _integer(state["observed"] + 1, "observed")
            state["count"] += 1
            state["observed"] += 1
            current = state["count"]
            thresholds = settings["thresholds"]
            crossed = (current in thresholds if thresholds is not None
                       else current % settings["interval"] == 0)
            strong = current == settings["strong_at"]
            if settings["enabled"] and (crossed or strong) and current not in state["notified"]:
                state["reminders"].append({"threshold": current,
                    "strength": "strong" if strong else "normal",
                    "message": "建議整理上下文並考慮另開對話；不會自動切換。",
                    "known_total": state["known_total"],
                    "count_basis": "calibrated_total" if state["known_total"] else "observed_since"})
                state["notified"].append(current)
        state["events"].append(event)
        _write(path, state)
        return {**_view(settings, state), "duplicate": False}
