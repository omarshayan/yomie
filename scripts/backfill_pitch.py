"""Backfill pitch_accent on vocab cards that were annotated with null pitch.

The annotation prompt permits `pitch_accent: null` when the annotator is
unsure, so a handful of common words (持つ, 進む, 東京, 一人, …) ended up with
no pitch. This asks Sonnet for the standard Tokyo-dialect accent of each such
word in one batch and writes it back into card_data (both the top-level field
and meanings[0], mirroring how the UI reads it).

Run on the droplet (where DATABASE_URL points at the docker Postgres):
    python scripts/backfill_pitch.py            # apply
    python scripts/backfill_pitch.py --dry-run  # print, don't write
"""
import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anthropic
from dotenv import load_dotenv
from lib.db import get_conn, release_conn

load_dotenv()

MODEL = "claude-sonnet-4-5"
client = anthropic.Anthropic()


def fetch_missing(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, item_key,
                   card_data->>'base_reading' AS base_reading,
                   card_data->>'reading'      AS reading
            FROM cards
            WHERE card_type = 'vocab'
              AND (card_data->>'pitch_accent') IS NULL
              AND (card_data->'meanings'->0->>'pitch_accent') IS NULL
            ORDER BY id
        """)
        rows = cur.fetchall()
    return [
        {"id": r[0], "word": r[1], "reading": r[2] or r[3] or ""}
        for r in rows
    ]


def ask_pitch(items):
    """Return {word: accent|None} from Sonnet for the given word list."""
    listing = "\n".join(f"{it['word']}（{it['reading']}）" for it in items)
    system = (
        "You are a Japanese phonetics reference. For each word give its "
        "STANDARD Tokyo-dialect pitch accent as an integer:\n"
        "  0 = heiban (flat, no drop)\n"
        "  1 = atamadaka (drops after mora 1)\n"
        "  n = drops after the nth mora\n"
        "Count in MORA (ゃゅょ and small vowels fuse with the preceding kana; "
        "long vowels and っ and ん each count as their own mora).\n"
        "ALWAYS give an integer — never null. If a word has variable or "
        "uncertain accent, give the most common standard reading (use 0 only "
        "if it is genuinely heiban).\n"
        'Reply with ONLY a JSON object mapping each word (surface, exactly as '
        'given) to its integer accent, e.g. {"東京": 0, "一人": 2}. No prose.'
    )
    msg = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        system=system,
        messages=[{"role": "user", "content": listing}],
    )
    text = msg.content[0].text.strip()
    # tolerate ```json fences
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):text.rfind("}") + 1]
    return json.loads(text)


def apply_updates(conn, items, pitch_map, dry_run):
    updated = 0
    for it in items:
        accent = pitch_map.get(it["word"])
        if accent is None:
            # Never leave a card without pitch — default to heiban.
            print(f"  {it['word']} — no accent returned, defaulting to 0 (heiban)")
            accent = 0
        accent = int(accent)
        print(f"  {it['word']}（{it['reading']}）→ {accent}")
        if dry_run:
            updated += 1
            continue
        with conn.cursor() as cur:
            # set top-level pitch_accent, and meanings[0].pitch_accent if present
            cur.execute("""
                UPDATE cards
                SET card_data = jsonb_set(
                    CASE
                      WHEN card_data ? 'meanings'
                       AND jsonb_array_length(card_data->'meanings') > 0
                      THEN jsonb_set(card_data, '{meanings,0,pitch_accent}', %s::jsonb)
                      ELSE card_data
                    END,
                    '{pitch_accent}', %s::jsonb)
                WHERE id = %s
            """, (json.dumps(accent), json.dumps(accent), it["id"]))
        updated += 1
    if not dry_run:
        conn.commit()
    return updated


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    try:
        items = fetch_missing(conn)
        print(f"{len(items)} vocab card(s) missing pitch accent")
        if not items:
            return
        pitch_map = ask_pitch(items)
        n = apply_updates(conn, items, pitch_map, args.dry_run)
        print(f"{'(dry-run) would update' if args.dry_run else 'updated'} {n} card(s)")
    finally:
        release_conn(conn)


if __name__ == "__main__":
    main()
