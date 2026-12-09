"""
Repair passages where a script turn without a terminator merged into the next one.

The sentence splitters close only on 。！？, so a line like 「店員：何名様ですか」
(pinned staff lines came through without 。) ran straight into シャヤ's reply:
one rendered sentence, one speaker label, one audio clip, one breakdown.
generate.py now terminates every line before annotation; this fixes passages
saved before that.

For each passage: terminate its lines, insert the missing 。 tokens (existing
annotations are kept), reuse every breakdown whose sentence is unchanged and
generate only the new ones, re-derive speakers from the script labels, then
rebuild the audio.

Usage:
    python scripts/fix_line_breaks.py <passage_id> [<passage_id> ...]
    python scripts/fix_line_breaks.py --all      # every passage with a merged turn
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn
from lib.kanji import (terminate_lines, sentences_spanning_lines, restore_terminal_tokens,
                       group_tokens_into_sentences, split_sentences)
from generate import attribute_speakers, breakdown_for_group
from regen_audio import regen


def _surface(group):
    return ''.join(t.get('surface', '') for t in group)


def fix(conn, passage_id):
    with conn.cursor() as cur:
        cur.execute("SELECT raw_text, tokens, sentence_breakdowns, title"
                    " FROM passages WHERE id=%s", (passage_id,))
        row = cur.fetchone()
    if not row:
        print(f"  {passage_id}: not found")
        return
    raw_text, tokens, breakdowns, title = row
    merged = sentences_spanning_lines(raw_text)
    if not merged:
        print(f"  {passage_id} — {title}: no merged turns, skipped")
        return
    print(f"  {passage_id} — {title}: {len(merged)} merged turn(s)")

    new_text = terminate_lines(raw_text)
    new_tokens = restore_terminal_tokens(tokens, new_text)
    groups = group_tokens_into_sentences(new_tokens, raw_text=new_text)
    speakers = attribute_speakers(new_text)
    n = len(split_sentences(new_text))
    if sentences_spanning_lines(new_text) or len(groups) != n or len(speakers) != n:
        print(f"    alignment still broken ({len(groups)} groups, {n} sentences, "
              f"{len(speakers)} speakers) — not saved")
        return

    old_groups = group_tokens_into_sentences(tokens, raw_text=raw_text)
    known = {_surface(g): b for g, b in zip(old_groups, breakdowns or [])}
    new_breakdowns = []
    for g in groups:
        s = _surface(g)
        if s not in known:
            print(f"    breakdown: {s}")
            known[s] = breakdown_for_group(g)
        new_breakdowns.append(known[s])

    with conn.cursor() as cur:
        cur.execute(
            "UPDATE passages SET raw_text=%s, tokens=%s::jsonb, sentence_breakdowns=%s::jsonb,"
            " sentence_speakers=%s::jsonb WHERE id=%s",
            (new_text, json.dumps(new_tokens, ensure_ascii=False),
             json.dumps(new_breakdowns, ensure_ascii=False), json.dumps(speakers), passage_id),
        )
    conn.commit()
    print(f"    → {n} sentences (was {len(old_groups)}), "
          f"{len(new_tokens) - len(tokens)} 。 token(s) added")
    regen(conn, passage_id)


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)

    conn = get_conn()
    try:
        if args[0] == "--all":
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM passages ORDER BY generated_at")
                args = [r[0] for r in cur.fetchall()]
        for pid in args:
            fix(conn, pid)
    finally:
        conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
