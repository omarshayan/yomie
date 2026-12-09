"""Backfill `pos` (part of speech) onto existing vocab cards.

POS was never captured at add time (VocabAddRequest had no pos field), but it
lives on every passage token. For each vocab card we look up its source
passage's tokens and copy the pos of the token whose surface (or base) matches.

Run on the droplet:
    python scripts/backfill_vocab_pos.py            # apply
    python scripts/backfill_vocab_pos.py --dry-run  # print, don't write
"""
import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from lib.db import get_conn, release_conn

load_dotenv()


def load_passage_tokens(conn):
    """passage_id -> list of token dicts."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, tokens FROM passages")
        return {str(pid): (toks or []) for pid, toks in cur.fetchall()}


def pos_for(card_data, tokens):
    surface = card_data.get("surface") or ""
    base = card_data.get("base") or ""
    # Prefer an exact surface match, then a base match.
    for want, key in ((surface, "surface"), (base, "base")):
        if not want:
            continue
        for t in tokens:
            if t.get(key) == want and t.get("pos"):
                return t["pos"]
    # last resort: any token whose base or surface equals either of ours
    for t in tokens:
        if t.get("pos") and (t.get("surface") in (surface, base) or t.get("base") in (surface, base)):
            return t["pos"]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    try:
        tokens_by_passage = load_passage_tokens(conn)
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, item_key, card_data
                FROM cards WHERE card_type = 'vocab'
                ORDER BY id
            """)
            rows = cur.fetchall()

        updated = 0
        unresolved = []
        for cid, key, cd in rows:
            cd = cd or {}
            if cd.get("pos"):
                continue  # already has one
            toks = tokens_by_passage.get(str(cd.get("passage_id") or ""), [])
            pos = pos_for(cd, toks)
            if not pos:
                unresolved.append(key)
                continue
            print(f"  {key} → {pos}")
            updated += 1
            if not args.dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE cards SET card_data = jsonb_set(card_data, '{pos}', %s::jsonb) WHERE id = %s",
                        (json.dumps(pos), cid),
                    )
        if not args.dry_run:
            conn.commit()

        print(f"\n{'(dry-run) would update' if args.dry_run else 'updated'} {updated} card(s)")
        if unresolved:
            print(f"unresolved ({len(unresolved)}): {', '.join(unresolved)}")
    finally:
        release_conn(conn)


if __name__ == "__main__":
    main()
