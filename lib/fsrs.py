"""
Pure SM-2 scheduler matching Anki's defaults.

Two-button rating system:
  1 = Missed (Again in Anki)
  3 = Got it (Good in Anki)
Hard/Easy buttons are not exposed. Ease factor is held constant (no per-card
difficulty drift).

Anki defaults reproduced here:
- Learning steps: 1m → 10m → graduate to Review at 1 day
- Graduating interval: 1 day
- Good multiplier: 2.5×
- Relearning step on lapse: 10m → back to Review at 1 day
- Min interval: 1 day; intervals get small fuzz so cards don't pile up

The cards table still has stability/difficulty columns (legacy from FSRS days);
this scheduler keeps them populated for backward compatibility but the values
are not used algorithmically. The source of truth is `scheduled_days` + state.
"""
from datetime import datetime, timezone, timedelta
import random as _random
import math

# ── Anki defaults ─────────────────────────────────────────────
LEARNING_STEPS_SEC = [60, 600]     # 1 minute, 10 minutes
RELEARNING_STEP_SEC = 600          # 10 minutes
GRADUATING_INTERVAL_D = 1          # interval after passing all learning steps
GOOD_MULTIPLIER = 2.5              # interval × 2.5 on Good
MIN_INTERVAL_D = 1
MAX_INTERVAL_D = 365 * 50          # 50-year sanity cap

# State names — preserved from FSRS era so DB enums don't change
_VALID_STATES = {"new", "learning", "review", "relearning"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(v):
    if v is None or isinstance(v, datetime):
        return v
    s = str(v)
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _fuzz(interval_days: float, seed: int) -> float:
    """Anki-style interval fuzz. Deterministic per (seed) so previews match
    the actual saved interval."""
    rng = _random.Random(seed)
    if interval_days < 2.5:
        return interval_days
    if interval_days < 7:
        spread = 0.15            # ±15%
    elif interval_days < 30:
        spread = 0.10            # ±10%
    else:
        spread = 0.05            # ±5%
    return interval_days * (1 + rng.uniform(-spread, spread))


def new_card() -> dict:
    now = _now()
    return {
        "due_at": now.isoformat(),
        "last_review": None,
        "scheduled_days": 0,
        "elapsed_days": 0,
        "stability": None,
        "difficulty": 5.0,
        "state": "learning",
        "step": 0,
        "reps": 0,
        "lapses": 0,
    }


def _format_interval(seconds: float) -> str:
    if seconds < 60:
        return "<1m"
    if seconds < 3600:
        return f"{int(seconds / 60)}m"
    if seconds < 86400:
        return f"{int(seconds / 3600)}h"
    days = seconds / 86400
    if days < 30:
        return f"{round(days)}d"
    if days < 365:
        return f"{round(days / 30)}mo"
    return f"{round(days / 365)}y"


def _compute_next(card_dict: dict, rating: int):
    """Pure function — given current card state + rating (1 or 3), compute the
    new state. Returns (new_state, new_step, new_interval_days, due_at, last_review)."""
    if rating not in (1, 3):
        rating = 3
    now = _now()
    state = (card_dict.get("state") or "learning").lower()
    if state not in _VALID_STATES:
        state = "learning"
    step = card_dict.get("step") or 0
    interval = float(card_dict.get("scheduled_days") or 0)

    # Seed for deterministic fuzz: card.id × reps gives a stable per-rep seed
    seed_base = int(card_dict.get("id") or 0)
    reps = int(card_dict.get("reps") or 0)
    fuzz_seed = seed_base * 1000 + reps + rating

    new_state = state
    new_step = step
    new_interval = interval
    due_delta_sec = None  # if set, due_at = now + this

    if state in ("new", "learning"):
        if rating == 1:
            new_step = 0
            new_state = "learning"
        else:  # Got it
            new_step = step + 1
            if new_step >= len(LEARNING_STEPS_SEC):
                # Graduate
                new_state = "review"
                new_interval = float(GRADUATING_INTERVAL_D)
                new_step = 0
        if new_state == "learning":
            due_delta_sec = LEARNING_STEPS_SEC[new_step]

    elif state == "review":
        if rating == 1:
            # Lapse → relearning queue, interval will reset
            new_state = "relearning"
            new_step = 0
            new_interval = 0.0
            due_delta_sec = RELEARNING_STEP_SEC
        else:
            old_iv = max(MIN_INTERVAL_D, interval)
            new_interval = old_iv * GOOD_MULTIPLIER
            # Anki uses half-away-from-zero rounding (not Python's banker's), and
            # enforces strictly-increasing intervals via max(rounded, prev+1).
            # Apply both before fuzz, matching Anki's order of operations.
            new_interval = math.floor(new_interval + 0.5)
            new_interval = max(new_interval, old_iv + 1)
            new_interval = _fuzz(new_interval, fuzz_seed)
            new_interval = max(MIN_INTERVAL_D, min(MAX_INTERVAL_D, new_interval))

    elif state == "relearning":
        if rating == 1:
            new_state = "relearning"
            new_step = 0
            due_delta_sec = RELEARNING_STEP_SEC
        else:
            # Back to review with the graduating interval (Anki behavior on relearn step pass)
            new_state = "review"
            new_interval = float(GRADUATING_INTERVAL_D)
            new_step = 0

    if new_state == "review":
        due = now + timedelta(days=new_interval)
    else:
        due = now + timedelta(seconds=due_delta_sec or 0)

    return new_state, new_step, new_interval, due, now


def review(card_dict: dict, rating: int) -> tuple[dict, dict]:
    """Apply a rating and return (updated_card_dict, log_dict). Mirrors the
    interface that api/main.py expects."""
    state_before = (card_dict.get("state") or "learning").lower()
    new_state, new_step, new_interval, due, now = _compute_next(card_dict, rating)

    reps = int(card_dict.get("reps") or 0) + 1
    lapses = int(card_dict.get("lapses") or 0)
    if rating == 1 and state_before == "review":
        lapses += 1

    result = {
        "due_at": due.isoformat(),
        "last_review": now.isoformat(),
        "scheduled_days": int(math.floor(new_interval + 0.5)) if new_state == "review" else 0,
        "elapsed_days": 0,
        # legacy columns — keep populated so existing DB code doesn't choke
        "stability": float(new_interval) if new_state == "review" else None,
        "difficulty": 5.0,
        "state": new_state,
        "step": new_step if new_state != "review" else None,
        "reps": reps,
        "lapses": lapses,
    }
    log = {
        "rating": rating,
        "state_before": state_before,
        "state_after": new_state,
        "stability": float(new_interval) if new_state == "review" else 0.0,
        "difficulty": 5.0,
        "scheduled_days": int(math.floor(new_interval + 0.5)) if new_state == "review" else 0,
    }
    return result, log


def preview_intervals(card_dict: dict) -> dict:
    """Return {1: "10m", 3: "5d"} preview labels for the two ratings.
    Returns 4 entries so the existing UI keys (1/2/3/4) all work, even though
    only 1 and 3 are real ratings."""
    out = {}
    for rating in (1, 2, 3, 4):
        _, _, _, due, now = _compute_next(card_dict, rating)
        out[rating] = _format_interval((due - now).total_seconds())
    return out
