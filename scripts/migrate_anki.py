"""
One-time migration: import kanji + vocab card state from Anki into our FSRS cards table.

Run ONCE with Anki open and AnkiConnect available.
After this, the app owns all review state and Anki is no longer needed.

Usage:
    .venv/bin/python scripts/migrate_anki.py [--dry-run]
"""
import sys
import json
import math
import urllib.request
from pathlib import Path
from datetime import datetime, timezone, timedelta

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn
from lib.fsrs import new_card

ANKICONNECT_URL = "http://localhost:8765"
RTK_DECK = "Remembering the Kanji 1, 6th edition (2200 kanji)"
VOCAB_DECK = "Nihongo Reader Vocab"

DRY_RUN = "--dry-run" in sys.argv


def ankiconnect(action, **params):
    payload = json.dumps({"action": action, "version": 6, "params": params}).encode()
    req = urllib.request.Request(ANKICONNECT_URL, payload, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read())
    if result.get("error"):
        raise RuntimeError(f"AnkiConnect error: {result['error']}")
    return result["result"]


def anki_interval_to_fsrs(interval_days: int, ease: int, reps: int) -> dict:
    """
    Convert Anki card state to an approximate FSRS card dict.

    Anki ease: 1300-2500 (scaled by 10 in internal format).
    FSRS stability: roughly equal to the current interval.
    FSRS difficulty: map ease (high ease → low difficulty).
    """
    now = datetime.now(timezone.utc)

    if interval_days <= 0:
        # Still in learning phase
        base = new_card()
        base["state"] = "learning"
        return base

    # Approximate FSRS stability from interval
    # stability ≈ interval (FSRS defines stability as days to 90% retention)
    stability = float(max(interval_days, 1))

    # Map Anki ease (1300-2500) to FSRS difficulty (1-10, lower is easier)
    # Anki ease 2500 → difficulty ~3.0 (easy); ease 1300 → difficulty ~7.0 (hard)
    ease_f = ease / 1000.0  # 1.3 to 2.5
    difficulty = max(1.0, min(10.0, 10.0 - (ease_f - 1.3) / (2.5 - 1.3) * 7.0))

    due_at = now + timedelta(days=interval_days)

    return {
        "due_at": due_at.isoformat(),
        "stability": stability,
        "difficulty": difficulty,
        "elapsed_days": 0,
        "scheduled_days": interval_days,
        "reps": reps,
        "lapses": 0,
        "state": "review",
        "last_review": None,
        "step": None,
    }


def migrate_kanji(conn):
    print("Fetching RTK cards from Anki…")
    card_ids = ankiconnect("findCards", query=f'deck:"{RTK_DECK}" -is:suspended')
    print(f"  Found {len(card_ids)} unsuspended RTK cards")

    if not card_ids:
        return 0

    cards_info = ankiconnect("cardsInfo", cards=card_ids)

    inserted = 0
    skipped = 0
    with conn.cursor() as cur:
        for card in cards_info:
            fields = card.get("fields", {})
            kanji_char = fields.get("Kanji", {}).get("value", "").strip()
            # Fallback: try Front field (some deck variants)
            if not kanji_char:
                kanji_char = fields.get("Front", {}).get("value", "").strip()
            # Extract first CJK character in case of extra markup
            kanji_char = next((c for c in kanji_char if 0x4E00 <= ord(c) <= 0x9FFF), None)
            if not kanji_char:
                skipped += 1
                continue

            interval = card.get("interval", 0)
            ease = card.get("factor", 2500)
            reps = card.get("reps", 0)
            fsrs = anki_interval_to_fsrs(interval, ease, reps)

            item_key = kanji_char

            if not DRY_RUN:
                cur.execute(
                    """
                    INSERT INTO cards (card_type, item_key, due_at, stability, difficulty,
                        elapsed_days, scheduled_days, reps, lapses, state, last_review, step)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (card_type, item_key) DO UPDATE SET
                        due_at = EXCLUDED.due_at,
                        stability = EXCLUDED.stability,
                        difficulty = EXCLUDED.difficulty,
                        scheduled_days = EXCLUDED.scheduled_days,
                        reps = EXCLUDED.reps,
                        state = EXCLUDED.state
                    """,
                    (
                        "kanji", item_key,
                        fsrs["due_at"], fsrs["stability"], fsrs["difficulty"],
                        fsrs["elapsed_days"], fsrs["scheduled_days"],
                        fsrs["reps"], fsrs["lapses"], fsrs["state"],
                        fsrs["last_review"], fsrs["step"],
                    ),
                )
            inserted += 1

    if not DRY_RUN:
        conn.commit()
    print(f"  Migrated {inserted} kanji cards ({skipped} skipped)")
    return inserted


def migrate_stories(conn):
    """Pull Story field from Anki RTK cards into known_kanji.story."""
    print("Fetching stories from Anki RTK cards…")
    card_ids = ankiconnect("findCards", query=f'deck:"{RTK_DECK}"')
    if not card_ids:
        return 0

    # Get note IDs
    notes_info = ankiconnect("cardsToNotes", cards=card_ids)
    note_ids = list(set(notes_info))
    notes = ankiconnect("notesInfo", notes=note_ids)

    updated = 0
    with conn.cursor() as cur:
        for note in notes:
            fields = note.get("fields", {})
            raw_kanji = fields.get("Kanji", {}).get("value", "").strip()
            if not raw_kanji:
                raw_kanji = fields.get("Front", {}).get("value", "").strip()
            story = fields.get("Story", {}).get("value", "").strip()
            keyword = fields.get("Keyword", {}).get("value", "").strip()

            if not raw_kanji or not story:
                continue

            kanji_char = next((c for c in raw_kanji if 0x4E00 <= ord(c) <= 0x9FFF), None)
            if not kanji_char:
                continue

            if not DRY_RUN:
                cur.execute(
                    """
                    UPDATE known_kanji SET story = %s WHERE character = %s
                    """,
                    (story, kanji_char),
                )
                # Also update kanji_data
                cur.execute(
                    """
                    INSERT INTO kanji_data (rtk_index, character, keyword, story)
                    SELECT rtk_index, %s, %s, %s FROM known_kanji WHERE character = %s
                    ON CONFLICT (rtk_index) DO UPDATE SET story = EXCLUDED.story
                    """,
                    (kanji_char, keyword or None, story, kanji_char),
                )
            updated += 1

    if not DRY_RUN:
        conn.commit()
    print(f"  Migrated {updated} stories")
    return updated


def migrate_vocab(conn):
    print("Fetching vocab cards from Anki…")
    try:
        card_ids = ankiconnect("findCards", query=f'deck:"{VOCAB_DECK}"')
    except RuntimeError as e:
        print(f"  Vocab deck not found or empty: {e}")
        return 0

    if not card_ids:
        print("  No vocab cards found")
        return 0

    cards_info = ankiconnect("cardsInfo", cards=card_ids)

    inserted = 0
    with conn.cursor() as cur:
        for card in cards_info:
            front = card.get("fields", {}).get("Front", {}).get("value", "").strip()
            if not front:
                continue
            # Remove [sound:...] tags
            import re
            front = re.sub(r"\[sound:[^\]]+\]", "", front).strip()
            if not front:
                continue

            interval = card.get("interval", 0)
            ease = card.get("factor", 2500)
            reps = card.get("reps", 0)
            fsrs = anki_interval_to_fsrs(interval, ease, reps)

            if not DRY_RUN:
                cur.execute(
                    """
                    INSERT INTO cards (card_type, item_key, due_at, stability, difficulty,
                        elapsed_days, scheduled_days, reps, lapses, state, last_review, step)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (card_type, item_key) DO NOTHING
                    """,
                    (
                        "vocab", front,
                        fsrs["due_at"], fsrs["stability"], fsrs["difficulty"],
                        fsrs["elapsed_days"], fsrs["scheduled_days"],
                        fsrs["reps"], fsrs["lapses"], fsrs["state"],
                        fsrs["last_review"], fsrs["step"],
                    ),
                )
            inserted += 1

    if not DRY_RUN:
        conn.commit()
    print(f"  Migrated {inserted} vocab cards")
    return inserted


def main():
    if DRY_RUN:
        print("DRY RUN — no database writes")

    conn = get_conn()
    try:
        kanji_count = migrate_kanji(conn)
        story_count = migrate_stories(conn)
        vocab_count = migrate_vocab(conn)

        print(f"\nMigration complete:")
        print(f"  Kanji cards: {kanji_count}")
        print(f"  Stories:     {story_count}")
        print(f"  Vocab cards: {vocab_count}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
