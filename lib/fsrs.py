"""
FSRS-5 wrapper around the `fsrs` package.
Converts between our Postgres card dicts and the library's Card objects.
"""
from datetime import datetime, timezone, timedelta
from fsrs import Scheduler, Card, Rating, State

try:
    from zoneinfo import ZoneInfo
    _LOCAL_TZ = ZoneInfo("America/New_York")
except Exception:
    _LOCAL_TZ = None

# Reviews done before this hour (local) count as the previous calendar day
ROLLOVER_HOUR = 4

_scheduler = Scheduler()


def _logical_now() -> datetime:
    """Anchor 'now' to a 4 AM rollover. If real now is in the early-morning grace
    window (00:00–04:00 local), shift to 23:59 the previous local day so FSRS
    treats it as part of the prior day's review session."""
    real_now = datetime.now(timezone.utc)
    if _LOCAL_TZ is None:
        return real_now
    local = real_now.astimezone(_LOCAL_TZ)
    if local.hour < ROLLOVER_HOUR:
        shifted = (local - timedelta(days=1)).replace(hour=23, minute=59, second=0, microsecond=0)
        return shifted.astimezone(timezone.utc)
    return real_now

# Map string state names to State enum
_STATE_MAP = {
    "new": State.Learning,       # new cards start in Learning
    "learning": State.Learning,
    "review": State.Review,
    "relearning": State.Relearning,
}
_STATE_NAME = {
    State.Learning: "learning",
    State.Review: "review",
    State.Relearning: "relearning",
}


def new_card() -> dict:
    card = Card()
    return _card_to_dict(card)


def review(card_dict: dict, rating: int) -> tuple[dict, dict]:
    """
    Given a stored card dict and a rating (1=Again, 2=Hard, 3=Good, 4=Easy),
    return (updated_card_dict, review_log_dict).
    """
    card = _dict_to_card(card_dict)
    r = Rating(rating)
    now = _logical_now()
    updated_card, log = _scheduler.review_card(card, r, review_datetime=now)
    return _card_to_dict(updated_card), {
        "rating": rating,
        "state_before": _STATE_NAME.get(card.state, "learning"),
        "state_after": _STATE_NAME.get(updated_card.state, "learning"),
        "stability": updated_card.stability,
        "difficulty": updated_card.difficulty,
        "scheduled_days": updated_card.scheduled_days if hasattr(updated_card, "scheduled_days") else 0,
    }


def _card_to_dict(card: Card) -> dict:
    due = card.due
    if due is None:
        due = datetime.now(timezone.utc)
    due_str = due.isoformat() if isinstance(due, datetime) else str(due)

    last_review = card.last_review
    last_review_str = last_review.isoformat() if isinstance(last_review, datetime) else None

    # Compute scheduled_days from the actual interval — the fsrs library doesn't
    # always populate it directly, so derive it ourselves.
    sched_days = getattr(card, "scheduled_days", 0) or 0
    if isinstance(due, datetime) and isinstance(last_review, datetime):
        derived = (due - last_review).total_seconds() / 86400
        sched_days = max(sched_days, round(derived))

    return {
        "due_at": due_str,
        "stability": card.stability,
        "difficulty": card.difficulty,
        "elapsed_days": getattr(card, "elapsed_days", 0) or 0,
        "scheduled_days": sched_days,
        "reps": getattr(card, "reps", 0) or 0,
        "lapses": getattr(card, "lapses", 0) or 0,
        "state": _STATE_NAME.get(card.state, "learning"),
        "last_review": last_review_str,
        "step": card.step,
    }


def _dict_to_card(d: dict) -> Card:
    card = Card()
    card.due = _parse_dt(d.get("due_at"))
    # Leave stability/difficulty as None for truly new cards so FSRS initialises them
    stab = d.get("stability")
    diff = d.get("difficulty")
    card.stability = float(stab) if stab else None
    card.difficulty = float(diff) if diff else None
    card.last_review = _parse_dt(d["last_review"]) if d.get("last_review") else None
    state_key = (d.get("state") or "new").lower()
    card.state = _STATE_MAP.get(state_key, State.Learning)
    if d.get("step") is not None:
        card.step = d["step"]
    return card


def _parse_dt(s) -> datetime:
    if not s:
        return datetime.now(timezone.utc)
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
