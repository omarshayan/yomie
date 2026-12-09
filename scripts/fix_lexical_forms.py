"""One-off fixes for auxiliary/na-adjective lexical forms.

1. Rebuild the ようだ card: bare よう is not a real headword — ようだ is a fixed
   auxiliary unit. Restore だ, set an auxiliary meaning (no English infinitive),
   and attach a grammar note showing ようだ / ような / ように.
2. Fix ほのか: it is a na-adjective stem, not an adverb (ほのかに is its
   adverbial inflection). Correct the pos.

Run on the droplet:
    python scripts/fix_lexical_forms.py            # apply
    python scripts/fix_lexical_forms.py --dry-run
"""
import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from lib.db import get_conn, release_conn

load_dotenv()

YOUDA_NOTE = (
    "ようだ — auxiliary of resemblance/conjecture (“seems like; appears to be”). "
    "Attaches to nouns via の, or directly to a plain verb/adjective clause. It is a "
    "fixed unit — bare よう does not stand alone. Three inflected forms:\n"
    "• ようだ (predicative, ends a sentence): ごまのようだ = “it's like sesame.”\n"
    "• ような (attributive, modifies a noun): ごまのようなにおい = “a sesame-like smell.”\n"
    "• ように (adverbial, modifies a verb): ごまのように香る = “fragrant like sesame.”\n"
    "Pitch: the ① shown is for the standalone noun 様(よう); across ようだ/ような/ように "
    "the accent shifts with the surrounding phrase and is less fixed than content-word pitch."
)
YOUDA_DEF = "seems like; appears to be; looks as though"
YOUDA_CONTEXT_DEF = "like; -like; resembling"


def fix_youda(cd):
    cd["base"] = "ようだ"
    cd["base_reading"] = "ようだ"
    cd["reading"] = "ような"        # reading of the surface form that appeared
    cd["surface"] = "ような"        # keep — this is what gets highlighted in context
    cd["pos"] = "auxiliary"
    cd["base_definition"] = YOUDA_DEF
    cd["definition"] = YOUDA_CONTEXT_DEF
    cd["grammar_note"] = YOUDA_NOTE
    cd["pitch_accent"] = 1
    for m in cd.get("meanings") or []:
        m["base_definition"] = YOUDA_DEF
        m["definition"] = YOUDA_CONTEXT_DEF
        m["base_reading"] = "ようだ"
        m["reading"] = "ような"
        m["grammar_note"] = YOUDA_NOTE
        m["pitch_accent"] = 1
    return "ようだ", cd


def fix_honoka(cd):
    cd["pos"] = "na-adj"
    return "ほのか", cd


# current item_key -> fixer
FIXERS = {
    "よう": fix_youda,
    "ほのか": fix_honoka,
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, item_key, card_data FROM cards "
                "WHERE card_type='vocab' AND item_key = ANY(%s)",
                (list(FIXERS.keys()),),
            )
            rows = cur.fetchall()

        changed = 0
        for cid, key, cd in rows:
            cd = cd or {}
            new_key, new_cd = FIXERS[key](cd)
            print(f"  {key} → {new_key} (pos={new_cd.get('pos')})")
            changed += 1
            if not args.dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE cards SET item_key=%s, card_data=%s::jsonb WHERE id=%s",
                        (new_key, json.dumps(new_cd, ensure_ascii=False), cid),
                    )
        if not args.dry_run:
            conn.commit()
        print(f"\n{'(dry-run) would change' if args.dry_run else 'changed'} {changed} card(s)")
    finally:
        release_conn(conn)


if __name__ == "__main__":
    main()
