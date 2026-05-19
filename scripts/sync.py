#!/usr/bin/env python3
"""
sync.py — Pull unsuspended RTK kanji + mature vocab from Anki into Postgres.

Usage:
    python scripts/sync.py            # full sync
    python scripts/sync.py --probe    # print sample card data and exit (useful for verifying field names)

Requires:
    - Anki open with AnkiConnect add-on running (localhost:8765)
    - DATABASE_URL env var pointing at Railway Postgres
"""

import os
import sys
import json
import argparse
import urllib.request
from datetime import datetime, timezone

import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

load_dotenv()

ANKICONNECT_URL = "http://localhost:8765"
DATABASE_URL = os.environ["DATABASE_URL"]

RTK_DECK = "Remembering the Kanji 1, 6th edition (2200 kanji)"
VOCAB_DECK = "Nihongo Reader Vocab"

# Field name in the RTK note that holds the kanji character.
# Run with --probe to inspect your actual field names if this is wrong.
KANJI_FIELD = "Kanji"
RTK_INDEX_FIELD = "Heisig Number"
KEYWORD_FIELD = "Keyword"


# ── AnkiConnect helpers ────────────────────────────────────────────────────────

def anki(action, **params):
    payload = json.dumps({"action": action, "version": 6, "params": params}).encode()
    req = urllib.request.Request(ANKICONNECT_URL, payload, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read())
    if result.get("error"):
        raise RuntimeError(f"AnkiConnect error: {result['error']}")
    return result["result"]


def find_cards(query):
    return anki("findCards", query=query)


def notes_info(note_ids):
    return anki("notesInfo", notes=note_ids)


def cards_to_notes(card_ids):
    return anki("cardsToNotes", cards=card_ids)


# ── Kanji extraction ───────────────────────────────────────────────────────────

KANJI_RANGE = range(0x4E00, 0x9FFF + 1)

def is_kanji(ch):
    return ord(ch) in KANJI_RANGE

def extract_kanji_char(fields):
    """Pull a single kanji character out of note fields."""
    # Try the configured field name first
    if KANJI_FIELD in fields:
        value = fields[KANJI_FIELD]["value"].strip()
        # Strip any HTML tags (Anki sometimes wraps content)
        import re
        value = re.sub(r"<[^>]+>", "", value).strip()
        kanji_chars = [c for c in value if is_kanji(c)]
        if kanji_chars:
            return kanji_chars[0]

    # Fallback: scan all field values for a lone kanji character
    for field_name, field_data in fields.items():
        value = field_data["value"].strip()
        import re
        value = re.sub(r"<[^>]+>", "", value).strip()
        if len(value) == 1 and is_kanji(value):
            return value

    return None


def extract_rtk_index(fields):
    if RTK_INDEX_FIELD and RTK_INDEX_FIELD in fields:
        raw = fields[RTK_INDEX_FIELD]["value"].strip()
        try:
            return int(raw)
        except ValueError:
            pass
    return None


def extract_keyword(fields):
    if KEYWORD_FIELD and KEYWORD_FIELD in fields:
        import re
        value = fields[KEYWORD_FIELD]["value"].strip()
        value = re.sub(r"<[^>]+>", "", value).strip()
        return value or None
    return None


# ── Sync logic ─────────────────────────────────────────────────────────────────

def get_unsuspended_rtk_kanji():
    query = f'deck:"{RTK_DECK}" -is:suspended'
    card_ids = find_cards(query)
    if not card_ids:
        print(f"  No unsuspended cards found in deck: {RTK_DECK}")
        return []

    note_ids = cards_to_notes(card_ids)
    # Deduplicate (multiple cards can share a note)
    note_ids = list(set(note_ids))
    notes = notes_info(note_ids)

    kanji_rows = []
    skipped = 0
    for note in notes:
        char = extract_kanji_char(note["fields"])
        if char is None:
            skipped += 1
            continue
        rtk_idx = extract_rtk_index(note["fields"])
        keyword = extract_keyword(note["fields"])
        kanji_rows.append((char, rtk_idx, keyword))

    if skipped:
        print(f"  Warning: skipped {skipped} notes where no kanji character was found.")
        print(f"  Run with --probe to inspect field names.")

    return kanji_rows


def get_mature_vocab(mature_interval_days=21):
    query = f'deck:"{VOCAB_DECK}"'
    card_ids = find_cards(query)
    if not card_ids:
        return []

    cards = anki("cardsInfo", cards=card_ids)
    mature = []
    for card in cards:
        if card.get("interval", 0) >= mature_interval_days:
            # Front field is the word
            word = card["fields"].get("Front", {}).get("value", "").strip()
            if word:
                mature.append(word)
    return mature


def sync_kanji(conn, kanji_rows):
    if not kanji_rows:
        print("  No kanji to sync.")
        return

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO known_kanji (character, rtk_index, keyword)
            VALUES %s
            ON CONFLICT (character) DO UPDATE
                SET rtk_index = EXCLUDED.rtk_index,
                    keyword   = EXCLUDED.keyword
            """,
            [(char, idx, kw) for char, idx, kw in kanji_rows],
        )
    conn.commit()
    print(f"  Upserted {len(kanji_rows)} kanji into known_kanji.")


def sync_mature_vocab(conn, words):
    if not words:
        print("  No mature vocab to sync.")
        return

    with conn.cursor() as cur:
        for word in words:
            cur.execute(
                """
                UPDATE vocab_exposure
                SET anki_mature = TRUE
                WHERE word = %s
                """,
                (word,),
            )
    conn.commit()
    print(f"  Marked {len(words)} words as mature in vocab_exposure.")


# ── Probe mode ─────────────────────────────────────────────────────────────────

def probe():
    """Print sample card/note data so you can verify field names."""
    print(f"\n=== Probing deck: {RTK_DECK} ===")
    query = f'deck:"{RTK_DECK}" -is:suspended'
    card_ids = find_cards(query)
    print(f"Found {len(card_ids)} unsuspended cards.")

    if not card_ids:
        return

    sample_note_ids = list(set(cards_to_notes(card_ids[:20])))[:3]
    notes = notes_info(sample_note_ids)
    for note in notes:
        print(f"\nNote ID: {note['noteId']}")
        for field_name, field_data in note["fields"].items():
            print(f"  [{field_name}]: {repr(field_data['value'][:80])}")
        char = extract_kanji_char(note["fields"])
        print(f"  → extracted kanji: {repr(char)}")


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true", help="Inspect card fields and exit")
    args = parser.parse_args()

    if args.probe:
        probe()
        return

    print("Connecting to Postgres...")
    conn = psycopg2.connect(DATABASE_URL)

    print(f"\nFetching unsuspended RTK kanji from Anki...")
    kanji_rows = get_unsuspended_rtk_kanji()
    print(f"  Found {len(kanji_rows)} kanji.")
    sync_kanji(conn, kanji_rows)

    print(f"\nFetching mature vocab from Anki...")
    mature = get_mature_vocab()
    print(f"  Found {len(mature)} mature words.")
    sync_mature_vocab(conn, mature)

    conn.close()
    print("\nSync complete.")


if __name__ == "__main__":
    main()
