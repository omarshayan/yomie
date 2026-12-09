"""
Correct a single annotated token's `reading` in a passage's tokens jsonb.

Use when the annotation model assigns a wrong surface reading (e.g. 白んでいく
annotated しろんでいく when the verb 白む → しらむ makes it しらんでいく). Fixing the
token corrects both the hover-card reading and — after regen_audio — the spoken
audio, since both now derive from the same reading.

Usage:
    python scripts/fix_token_reading.py <passage_id> <surface> <new_reading>
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn


def main():
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(1)
    passage_id, surface, new_reading = sys.argv[1], sys.argv[2], sys.argv[3]

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT tokens FROM passages WHERE id=%s", (passage_id,))
            row = cur.fetchone()
        if not row:
            print(f"passage {passage_id} not found")
            sys.exit(1)
        tokens = row[0]

        changed = 0
        for t in tokens:
            if t.get("surface") == surface and t.get("reading") != new_reading:
                print(f"  {surface}: {t.get('reading')} → {new_reading}")
                t["reading"] = new_reading
                changed += 1

        if not changed:
            print(f"no token with surface '{surface}' needing change")
            return

        with conn.cursor() as cur:
            cur.execute("UPDATE passages SET tokens=%s::jsonb WHERE id=%s",
                        (json.dumps(tokens, ensure_ascii=False), passage_id))
        conn.commit()
        print(f"updated {changed} token(s)")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
