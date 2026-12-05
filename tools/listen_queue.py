"""Nightly Listen queue.

At most 3 episodes a night. A second run the same Toronto date does not take
another full batch. Items stay in date order. A failure stops the night
instead of skipping ahead. Holds consume a slot so the night does not quietly
fill the gap with a later episode.
"""
import hashlib

MAX_PER_NIGHT = 3
# After this many failed nights, park the item so one bad email cannot stall
# the queue forever. The item is labeled held and left for a person.
FAILS_BEFORE_HOLD = 2


def message_hash(message_id):
    return hashlib.sha256((message_id or "").encode("utf-8")).hexdigest()[:16]


def slots_remaining(state, toronto_date, limit=MAX_PER_NIGHT, force=False):
    if force or state.get("toronto_date") != toronto_date:
        return limit
    used = int(state.get("slots_used") or 0)
    return max(0, limit - used)


def select_batch(items, limit):
    """Oldest first. Never more than `limit`, even if older nights were missed."""
    ordered = sorted(items, key=lambda item: item.get("date") or 0)
    if limit <= 0:
        return []
    return ordered[:limit]


def note_slot(state, toronto_date):
    if state.get("toronto_date") != toronto_date:
        state["toronto_date"] = toronto_date
        state["slots_used"] = 0
        # Fail counts carry across days. A poison item should still get parked.
    state["slots_used"] = int(state.get("slots_used") or 0) + 1
    return state


def note_failure(state, message_id):
    counts = state.setdefault("fail_counts", {})
    key = message_hash(message_id)
    counts[key] = int(counts.get(key) or 0) + 1
    return counts[key]


def should_park(state, message_id):
    key = message_hash(message_id)
    return int((state.get("fail_counts") or {}).get(key) or 0) >= FAILS_BEFORE_HOLD


def clear_failure(state, message_id):
    counts = state.get("fail_counts") or {}
    counts.pop(message_hash(message_id), None)
    state["fail_counts"] = counts
