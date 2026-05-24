"""
FSRS-5 wrapper around the `fsrs` package.
Converts between our Postgres card dicts and the library's Card objects.
"""
from datetime import datetime, timezone, timedelta
from fsrs import Scheduler, Card, Rating, State

# Anki-like learning + relearning steps. Fail puts you back into a short step
# (10 min, same session), and a new card walks 1m → 10m → graduate to Review.
_LEARNING_STEPS = (timedelta(minutes=1), timedelta(minutes=10))
_RELEARNING_STEPS = (timedelta(minutes=10),)

try:
    from zoneinfo import ZoneInfo
    _LOCAL_TZ = ZoneInfo("America/New_York")
except Exception:
    _LOCAL_TZ = None

# Reviews done before this hour (local) count as the previous calendar day
ROLLOVER_HOUR = 4

# No learning/relearning steps: every rating gives a day-scale interval immediately.
# RTK kanji are pre-learned in Anki, vocab is encountered in passage context — neither
# needs FSRS's stepped learning phase. Without this, "Good" reschedules cards 10 min out
# and they cycle back into the queue instead of graduating.
_scheduler = Scheduler(
    learning_steps=_LEARNING_STEPS,
    relearning_steps=_RELEARNING_STEPS,
    desired_retention=0.9,
)


def _logical_now() -> datetime:
    """Real wall-clock time. The 4am rollover is applied at the 'is this card due today'
    SQL query layer, NOT to the FSRS scheduling timestamp — pinning review_datetime
    to a previous-day moment caused multiple reviews in the rollover window to share
    the same logical timestamp, which broke FSRS elapsed-time calculations."""
    return datetime.now(timezone.utc)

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


FIXED_DIFFICULTY = 5.0  # FSRS median; we don't expose Hard/Easy so difficulty stays constant


def review(card_dict: dict, rating: int) -> tuple[dict, dict]:
    """
    Given a stored card dict and a rating (1=Again, 3=Good only — we don't expose
    Hard or Easy), return (updated_card_dict, review_log_dict).
    """
    # Normalise: only Again (1) and Good (3) are real ratings; anything else → Good
    if rating not in (1, 3):
        rating = 3
    # Pin difficulty so it never drifts based on rating patterns
    card_dict = dict(card_dict)
    card_dict["difficulty"] = FIXED_DIFFICULTY
    card = _dict_to_card(card_dict)
    r = Rating(rating)
    now = _logical_now()
    updated_card, log = _scheduler.review_card(card, r, review_datetime=now)
    # Force difficulty back to constant before persisting
    updated_card.difficulty = FIXED_DIFFICULTY
    result = _card_to_dict(updated_card)
    # The FSRS Card class no longer exposes reps/lapses — track them ourselves
    # off the previous stored values so they actually increment in the DB.
    result["reps"] = (card_dict.get("reps") or 0) + 1
    result["lapses"] = (card_dict.get("lapses") or 0) + (1 if rating == 1 else 0)
    # Compute the actual scheduled interval — FSRS lib's scheduled_days is unreliable
    sched_days = 0
    if updated_card.due and updated_card.last_review:
        sched_days = max(0, round((updated_card.due - updated_card.last_review).total_seconds() / 86400))
    return result, {
        "rating": rating,
        "state_before": _STATE_NAME.get(card.state, "learning"),
        "state_after": _STATE_NAME.get(updated_card.state, "learning"),
        "stability": updated_card.stability,
        "difficulty": updated_card.difficulty,
        "scheduled_days": sched_days,
    }


def preview_intervals(card_dict: dict) -> dict:
    """For a given card, simulate each rating (1-4) without persisting and return
    short interval labels like {1: "<1m", 2: "10m", 3: "5d", 4: "8d"} for the UI."""
    out = {}
    now = _logical_now()
    for rating in (1, 2, 3, 4):
        c = _dict_to_card(card_dict)
        r = Rating(rating)
        try:
            updated, _ = _scheduler.review_card(c, r, review_datetime=now)
            delta_sec = (updated.due - now).total_seconds()
        except Exception:
            out[rating] = "?"
            continue
        if delta_sec < 60:
            out[rating] = "<1m"
        elif delta_sec < 3600:
            out[rating] = f"{int(delta_sec/60)}m"
        elif delta_sec < 86400:
            out[rating] = f"{int(delta_sec/3600)}h"
        elif delta_sec < 30*86400:
            out[rating] = f"{round(delta_sec/86400)}d"
        elif delta_sec < 365*86400:
            out[rating] = f"{round(delta_sec/(30*86400))}mo"
        else:
            out[rating] = f"{round(delta_sec/(365*86400))}y"
    return out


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
