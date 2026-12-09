"""Strip the copula だ from na-adjective / auxiliary vocab cards.

Words like ほのかだ / ようだ were stored with a trailing だ, but だ is the copula
sitting *after* the word, not part of it — dictionaries list these as ほのか /
よう. This normalises the dictionary-form fields (item_key, base, readings) to
the bare form. Surface fields (how the word appeared in its sentence, e.g.
ほのかに / ような) are left untouched.

Only words in EXPLICIT below are touched, so genuine だ-final words (からだ,
あいだ, まだ) are never harmed. Pitch is reset to null on changed cards so the
pitch backfill recomputes it for the new bare form.

Run on the droplet:
    python scripts/fix_da_forms.py            # apply
    python scripts/fix_da_forms.py --dry-run
"""
import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from lib.db import get_conn, release_conn

load_dotenv()

# old front-word (item_key) -> bare dictionary form.
# NOTE: auxiliary constructions (ようだ/みたいだ/そうだ) are intentionally NOT here —
# they keep their だ as a fixed unit. Only genuine na-adjective stems belong here.
EXPLICIT = {
    "ほのかだ": "ほのか",
}

FORM_FIELDS = ("base", "reading", "base_reading")


def strip_da(val, bare):
    """If val ends in だ, drop it; otherwise leave as-is."""
    if isinstance(val, str) and val.endswith("だ") and len(val) > 1:
        return val[:-1]
    return val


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
                (list(EXPLICIT.keys()),),
            )
            rows = cur.fetchall()

        changed = 0
        for cid, key, cd in rows:
            cd = cd or {}
            bare = EXPLICIT[key]
            print(f"  {key} → {bare}")

            for f in FORM_FIELDS:
                if f in cd:
                    cd[f] = strip_da(cd[f], bare)
            for m in cd.get("meanings") or []:
                for f in ("reading", "base_reading"):
                    if f in m:
                        m[f] = strip_da(m[f], bare)
            # reset pitch so it's recomputed for the bare form
            cd["pitch_accent"] = None
            for m in cd.get("meanings") or []:
                m["pitch_accent"] = None

            changed += 1
            if not args.dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE cards SET item_key = %s, card_data = %s::jsonb "
                        "WHERE id = %s",
                        (bare, json.dumps(cd, ensure_ascii=False), cid),
                    )
        if not args.dry_run:
            conn.commit()
        print(f"\n{'(dry-run) would change' if args.dry_run else 'changed'} {changed} card(s)")
    finally:
        release_conn(conn)


if __name__ == "__main__":
    main()
