"""
Export current FSRS card state back to an Anki .apkg file (cold backup).

Usage:
    .venv/bin/python scripts/export_anki.py [--out path/to/output.apkg]
"""
import sys
import random
import argparse
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).parent.parent))

import genanki
from lib.db import get_conn

# Fixed model/deck IDs so decks can be re-imported without duplication
KANJI_MODEL_ID = 1704432001
VOCAB_MODEL_ID  = 1704432002
KANJI_DECK_ID   = 2087654321
VOCAB_DECK_ID   = 2087654322


def make_kanji_model():
    return genanki.Model(
        KANJI_MODEL_ID,
        "Yomie Kanji",
        fields=[
            {"name": "Character"},
            {"name": "Keyword"},
            {"name": "Story"},
        ],
        templates=[{
            "name": "Recognition",
            "qfmt": "<div style='font-size:5em;font-family:serif'>{{Character}}</div>",
            "afmt": """{{FrontSide}}<hr>
<div style='font-size:1.8em;font-weight:bold'>{{Keyword}}</div>
{{#Story}}<div style='margin-top:12px;font-size:.9em;color:#555;white-space:pre-wrap'>{{Story}}</div>{{/Story}}
""",
        }],
    )


def make_vocab_model():
    return genanki.Model(
        VOCAB_MODEL_ID,
        "Yomie Vocab",
        fields=[
            {"name": "Front"},
            {"name": "Back"},
        ],
        templates=[{
            "name": "Card 1",
            "qfmt": "{{Front}}",
            "afmt": "{{FrontSide}}<hr>{{Back}}",
        }],
    )


def export(out_path: Path):
    conn = get_conn()

    kanji_deck = genanki.Deck(KANJI_DECK_ID, "Yomie Kanji Backup")
    vocab_deck  = genanki.Deck(VOCAB_DECK_ID, "Yomie Vocab Backup")
    kanji_model = make_kanji_model()
    vocab_model  = make_vocab_model()

    with conn.cursor() as cur:
        # Kanji cards
        cur.execute("""
            SELECT c.item_key, c.reps, c.lapses, c.state,
                   COALESCE(kk.keyword, kd.keyword) AS keyword,
                   COALESCE(kk.story, kd.story) AS story
            FROM cards c
            LEFT JOIN known_kanji kk ON c.card_type = 'kanji' AND kk.character = c.item_key
            LEFT JOIN kanji_data kd ON c.card_type = 'kanji' AND kd.character = c.item_key
            WHERE c.card_type = 'kanji'
            ORDER BY kk.rtk_index
        """)
        kanji_rows = cur.fetchall()

        # Vocab cards
        cur.execute("""
            SELECT c.item_key, c.reps, c.state
            FROM cards c
            WHERE c.card_type = 'vocab'
            ORDER BY c.id
        """)
        vocab_rows = cur.fetchall()

    conn.close()

    kanji_count = 0
    for char, reps, lapses, state, keyword, story in kanji_rows:
        note = genanki.Note(
            model=kanji_model,
            fields=[char, keyword or "", story or ""],
            guid=genanki.guid_for(f"yomie-kanji-{char}"),
        )
        kanji_deck.add_note(note)
        kanji_count += 1

    vocab_count = 0
    for word, reps, state in vocab_rows:
        note = genanki.Note(
            model=vocab_model,
            fields=[word, ""],
            guid=genanki.guid_for(f"yomie-vocab-{word}"),
        )
        vocab_deck.add_note(note)
        vocab_count += 1

    package = genanki.Package([kanji_deck, vocab_deck])
    package.write_to_file(str(out_path))

    print(f"Exported {kanji_count} kanji + {vocab_count} vocab cards → {out_path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="yomie_backup.apkg")
    args = parser.parse_args()
    export(Path(args.out))


if __name__ == "__main__":
    main()
