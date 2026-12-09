#!/usr/bin/env python3
"""Import a show's Japanese subtitle files as episodes (lib/media).

    python scripts/import_subs.py "Yuru Camp" subs/yurucamp/*.srt

The episode number is the last number in each filename. Importing only parses the
lines; an episode is annotated when you press Prepare on the passage list (or pass
--prepare N here). Re-importing leaves already prepared episodes alone.
"""
import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn, release_conn
from lib import media


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("show")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--prepare", type=int, help="also prepare this episode number now")
    a = ap.parse_args()
    conn = get_conn()
    media.ensure_table(conn)
    ids = {}
    for f in a.files:
        nums = re.findall(r"\d+", Path(f).stem)
        if not nums:
            print(f"skip {f}: no episode number in the name")
            continue
        n = int(nums[-1])
        ep_id, count = media.import_episode(conn, a.show, n, Path(f).read_text(encoding="utf-8-sig"))
        ids[n] = ep_id
        print(f"{a.show} {n}: {count} lines" + ("" if ep_id else " (already prepared — kept)"))
    release_conn(conn)
    if a.prepare and ids.get(a.prepare):
        media.prepare(ids[a.prepare])


if __name__ == "__main__":
    main()
