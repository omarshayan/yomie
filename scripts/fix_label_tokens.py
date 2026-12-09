"""
Remove speaker-label tokens (店員 / シャヤ) that the annotator put inside passage text.

Labels are script structure — the speaker is shown outside the dialogue — but the
annotator sometimes tokenized one, so it rendered inside the sentence
(店員いらっしゃいませ), was tappable as a word, and leaked into the breakdown.
generate.py now drops them at annotation time (lib.kanji.drop_label_tokens); this
repairs passages saved before that. Only breakdowns of sentences that actually
change are regenerated. Audio is untouched: labels were never spoken.

Usage:
    python scripts/fix_label_tokens.py <passage_id> [<passage_id> ...]
    python scripts/fix_label_tokens.py --all
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn
from lib.kanji import drop_label_tokens, group_tokens_into_sentences, split_sentences
from generate import breakdown_for_group


def _surface(group):
    return ''.join(t.get('surface', '') for t in group)


def fix(conn, passage_id):
    with conn.cursor() as cur:
        cur.execute("SELECT raw_text, tokens, sentence_breakdowns, title FROM passages WHERE id=%s",
                    (passage_id,))
        row = cur.fetchone()
    if not row:
        print(f"  {passage_id}: not found")
        return
    raw_text, tokens, breakdowns, title = row
    new_tokens, dropped = drop_label_tokens(tokens, raw_text)
    if not dropped:
        print(f"  {title}: clean")
        return

    old_groups = group_tokens_into_sentences(tokens, raw_text=raw_text)
    groups = group_tokens_into_sentences(new_tokens, raw_text=raw_text)
    if len(groups) != len(old_groups):
        print(f"  {title}: sentence count would change ({len(old_groups)} → {len(groups)}) — not saved")
        return
    known = {_surface(g): b for g, b in zip(old_groups, breakdowns or [])}
    new_breakdowns = []
    for g in groups:
        s = _surface(g)
        if s not in known:
            print(f"    breakdown: {s}")
            known[s] = breakdown_for_group(g)
        new_breakdowns.append(known[s])

    with conn.cursor() as cur:
        cur.execute("UPDATE passages SET tokens=%s::jsonb, sentence_breakdowns=%s::jsonb WHERE id=%s",
                    (json.dumps(new_tokens, ensure_ascii=False),
                     json.dumps(new_breakdowns, ensure_ascii=False), passage_id))
    conn.commit()
    print(f"  {title}: dropped {dropped} label token(s)")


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
