"""Backfill pitch from the accent dictionary (lib/pitch) — passages and vocab cards.

Passages: kana words get an accent_spelling, token pitch_accent is replaced by the
dictionary's where it has one (pitch_source 'dict' / 'model'), and sentence_pitch
— one accent-phrase line per sentence — is computed and stored.

Vocab cards: pitch_accent (card-level and per meaning) from the dictionary, using
the card's kanji_form for a kana card. Cards the dictionary can't answer keep
their value, marked pitch_source 'model'.

Run on the droplet:
    docker compose exec -T app python scripts/fix_pitch.py --dry-run
    docker compose exec -T app python scripts/fix_pitch.py
    docker compose exec -T app python scripts/fix_pitch.py --passages-only | --vocab-only
"""
import sys
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from lib.db import get_conn, release_conn
from lib.pitch import apply_pitch, word_accent

load_dotenv()


def fix_passages(conn, dry_run):
    with conn.cursor() as cur:
        cur.execute("SELECT id, title, raw_text, tokens FROM passages ORDER BY generated_at")
        rows = cur.fetchall()
    for pid, title, raw, tokens in rows:
        tokens = tokens or []
        before = [t.get("pitch_accent") for t in tokens]
        lines = apply_pitch(tokens, raw)
        changed = sum(1 for b, t in zip(before, tokens) if b != t.get("pitch_accent"))
        spelled = sum(1 for t in tokens if t.get("accent_spelling"))
        unsure = sum(ph[3] for ln in lines if ln for ph in ln["phrases"])
        print(f"{title}: {sum(l is not None for l in lines)}/{len(lines)} lines, "
              f"{changed} token pitches changed, {spelled} spellings, {unsure} uncertain phrases")
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute("UPDATE passages SET tokens=%s::jsonb, sentence_pitch=%s::jsonb WHERE id=%s",
                            (json.dumps(tokens, ensure_ascii=False),
                             json.dumps(lines, ensure_ascii=False), pid))
            conn.commit()


def _accent(word, reading, kanji_form):
    acc = word_accent(word, reading)
    if acc is None and kanji_form:
        acc = word_accent(kanji_form, reading)
    return acc


def fix_vocab(conn, dry_run):
    with conn.cursor() as cur:
        cur.execute("SELECT id, item_key, card_data FROM cards WHERE card_type = 'vocab' ORDER BY id")
        rows = cur.fetchall()
    changed = same = model = 0
    for cid, key, cd in rows:
        cd = cd or {}
        kf = cd.get("kanji_form")
        reading = cd.get("base_reading") or cd.get("reading") or ""
        acc = _accent(key, reading, kf)
        old = cd.get("pitch_accent")
        if acc is None:
            model += 1
            cd["pitch_source"] = "model"
        else:
            if acc != old:
                changed += 1
                print(f"  {key}（{reading}）{old} → {acc}")
            else:
                same += 1
            cd["pitch_accent"], cd["pitch_source"] = acc, "dict"
        for m in cd.get("meanings") or []:
            m_acc = _accent(key, m.get("base_reading") or m.get("reading") or reading, kf)
            if m_acc is not None:
                m["pitch_accent"], m["pitch_source"] = m_acc, "dict"
            elif m.get("pitch_accent") is not None:
                m["pitch_source"] = "model"
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s",
                            (json.dumps(cd, ensure_ascii=False), cid))
    if not dry_run:
        conn.commit()
    print(f"vocab: {changed} changed, {same} already right, {model} not in dictionary (kept, marked model)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--passages-only", action="store_true")
    ap.add_argument("--vocab-only", action="store_true")
    a = ap.parse_args()
    conn = get_conn()
    try:
        if not a.vocab_only:
            fix_passages(conn, a.dry_run)
        if not a.passages_only:
            fix_vocab(conn, a.dry_run)
    finally:
        release_conn(conn)


if __name__ == "__main__":
    main()
