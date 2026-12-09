"""Drop a productive お/ご from noun base forms — passages and vocab cards.

ご利用 → base 利用, お時間 → 時間 (lib/kanji.strip_honorific). Token surfaces keep
the prefix; a card keeps its surface and sentence (ご利用 in context), only its key,
base and base reading change — same card id, scheduling and history. The old key is
kept as card_data.honorific_key. A card whose stripped key already exists is
reported and left alone (merge it by hand).

Run on the droplet:
    docker compose exec -T app python scripts/fix_honorific_bases.py --dry-run
    docker compose exec -T app python scripts/fix_honorific_bases.py
"""
import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from lib.db import get_conn, release_conn
from lib.kanji import strip_honorific, strip_honorific_tokens, plain_definition
from lib.pitch import word_accent

load_dotenv()


def fix_passages(conn, dry_run):
    with conn.cursor() as cur:
        cur.execute("SELECT id, title, tokens FROM passages ORDER BY generated_at")
        rows = cur.fetchall()
    for pid, title, tokens in rows:
        tokens = tokens or []
        before = [(t.get("surface"), t.get("base")) for t in tokens]
        n = strip_honorific_tokens(tokens)
        # Bases already stripped (here or by the annotator: お荷物 → 荷物) — their base
        # definition still described the prefix.
        cleaned = 0
        for t in tokens:
            s, b = t.get("surface") or "", t.get("base") or ""
            if s[:1] in "おご" and b and b[:1] not in "おご" and t.get("base_definition"):
                d = plain_definition(t["base_definition"])
                if d != t["base_definition"]:
                    t["base_definition"], cleaned = d, cleaned + 1
        if cleaned:
            print(f"{title}: {cleaned} base definition(s) cleaned")
        if not n and not cleaned:
            continue
        if n:
            changed = sorted({f"{s}: {b} → {t['base']}" for (s, b), t in zip(before, tokens) if b != t.get("base")})
            print(f"{title}: {n} token(s) — " + "; ".join(changed))
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute("UPDATE passages SET tokens=%s::jsonb WHERE id=%s",
                            (json.dumps(tokens, ensure_ascii=False), pid))
    if not dry_run:
        conn.commit()


def _clean_definitions(cd):
    """Drop "(honorific ご- prefix…)" notes from a re-keyed card. True if anything changed."""
    changed = False
    for obj in [cd] + list(cd.get("meanings") or []):
        for f in ("definition", "base_definition"):
            if obj.get(f):
                d = plain_definition(obj[f])
                if d != obj[f]:
                    obj[f], changed = d, True
    return changed


def fix_cards(conn, dry_run):
    with conn.cursor() as cur:
        cur.execute("SELECT id, item_key, card_data FROM cards WHERE card_type = 'vocab' ORDER BY id")
        rows = cur.fetchall()
        cur.execute("SELECT item_key FROM cards WHERE card_type = 'vocab'")
        keys = {r[0] for r in cur.fetchall()}
    for cid, key, cd in rows:
        cd = cd or {}
        if cd.get("honorific_key"):               # already re-keyed: tidy definitions only
            if _clean_definitions(cd):
                print(f"  card {cid} {key}: definitions cleaned → {cd.get('definition')}")
                if not dry_run:
                    with conn.cursor() as cur:
                        cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s",
                                    (json.dumps(cd, ensure_ascii=False), cid))
            continue
        reading = cd.get("base_reading") or cd.get("reading") or ""
        new_key, new_reading = strip_honorific(key, reading, cd.get("pos"))
        if new_key == key:
            continue
        if new_key in keys:
            print(f"  card {cid} {key}: {new_key} already exists — left alone, merge by hand")
            continue
        acc = word_accent(new_key, new_reading)
        print(f"  card {cid}: {key}（{reading}）→ {new_key}（{new_reading}） pitch {cd.get('pitch_accent')} → "
              f"{acc if acc is not None else 'unchanged (not in dictionary)'}")
        cd["honorific_key"] = key
        _clean_definitions(cd)
        cd["base"], cd["base_reading"] = new_key, new_reading
        if acc is not None:
            cd["pitch_accent"], cd["pitch_source"] = acc, "dict"
        for m in cd.get("meanings") or []:
            m["base_reading"] = new_reading
            if acc is not None:
                m["pitch_accent"], m["pitch_source"] = acc, "dict"
        keys.add(new_key)
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute("UPDATE cards SET item_key=%s, card_data=%s::jsonb WHERE id=%s",
                            (new_key, json.dumps(cd, ensure_ascii=False), cid))
    if not dry_run:
        conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    conn = get_conn()
    try:
        fix_passages(conn, a.dry_run)
        fix_cards(conn, a.dry_run)
    finally:
        release_conn(conn)


if __name__ == "__main__":
    main()
