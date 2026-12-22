"""Pure, bounded handoff-card validation and record rotation; no I/O."""
from copy import deepcopy

CARD_FIELDS = ("goal", "completed", "in_progress", "remaining", "evidence",
               "do_not_redo", "key_quotes")
NATIVE_TERMINAL_STATES = frozenset({
    "completed", "failed", "interrupted", "cancelled", "withdrawn", "rejected",
})


def validate_card(card):
    """Return an independent validated card, or raise ValueError.

    Limits count Python string characters, not encoded bytes. Whitespace-only
    fields are empty; otherwise text is preserved exactly, including quotes.
    """
    if not isinstance(card, dict) or set(card) != set(CARD_FIELDS):
        raise ValueError("card must contain exactly the seven required fields")
    total = 0
    for field in CARD_FIELDS:
        text = card[field]
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError(f"{field} must be a nonblank string of at most 4000 characters")
        total += len(text)
    if total > 16000:
        raise ValueError("card text must not exceed 16000 characters in total")
    return deepcopy(card)


def render_card(card):
    """Render fixed field headings and verbatim text; do not infer any content."""
    validated = validate_card(card)
    return "\n\n".join(f"## {field}\n{validated[field]}" for field in CARD_FIELDS)


def prepare_new_record(record):
    """Archive the old binding in history, then remove current bindings.

    No clock is consulted: history preserves the supplied time (None if absent),
    rather than inventing a timestamp. An explicit native_submission must have
    a recognized terminal state, even when its value is empty or None.
    """
    if not isinstance(record, dict):
        raise ValueError("record must be a dict")
    if "native_submission" in record:
        submission = record["native_submission"]
        if (not isinstance(submission, dict)
                or not isinstance(submission.get("state"), str)
                or submission["state"] not in NATIVE_TERMINAL_STATES):
            raise ValueError("native_submission is not confirmed terminal")
    if "history" in record and (
            not isinstance(record["history"], list)
            or any(not isinstance(entry, dict) for entry in record["history"])):
        raise ValueError("history must be a list of records")
    result = deepcopy(record)
    previous = {"thread_id": result.get("thread_id"), "time": result.get("time")}
    if "native_submission" in result:
        previous["native_submission"] = result["native_submission"]
    result.setdefault("history", []).append(previous)
    for field in ("thread_id", "turn_id", "native_submission", "status"):
        result.pop(field, None)
    return result
