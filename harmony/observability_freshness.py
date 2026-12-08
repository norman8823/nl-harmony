"""Read-side freshness for live observability. Never used for execution authorization."""

from datetime import datetime
import math


LIVE_MAX_AGE = 30


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            return None
    if type(value) in (int, float):
        try:
            return value if math.isfinite(value) else None
        except OverflowError:
            return None
    return None


def reading(value, source, measured_at, max_age, *, now, expires_at=None, error=None, inclusive_age=False):
    """One server-classified reading. A failed refresh can retain a stale value."""
    measured_at = timestamp(measured_at)
    if value is None:
        state = "unreadable" if error else "absent"
    elif expires_at is not None and now >= expires_at:
        state, value = "expired", None
    elif measured_at is None:
        state = "unreadable"
    elif error or (max_age is not None and (now - measured_at > max_age
                                          or inclusive_age and now - measured_at == max_age)):
        state = "stale"
    else:
        state = "fresh"
    return {"value": value if state != "unreadable" else None, "source": source,
            "measured_at": measured_at, "max_age": max_age, "state": state, "error": error}


def run_activity(telemetry, started_at, now):
    """A recorder can be alive before or long after its latest model event."""
    event = telemetry.get("last_event_at")
    measured = timestamp(event)
    if measured is None:
        start = timestamp(started_at)
        sample = reading(None, "recorder stream", None, LIVE_MAX_AGE, now=now,
                         error="Invalid event timestamp" if event is not None else None)
        if start is not None:
            sample["quiet_since"] = start
        return sample
    return reading(telemetry, "recorder stream", measured, LIVE_MAX_AGE, now=now)


def activity_summary(sample):
    """Project event presence for surfaces that do not render the telemetry itself."""
    return {**sample, "value": True if sample.get("value") is not None else None}


def note_failure(health, source, count=1):
    if health is not None:
        health[source] = health.get(source, 0) + count
