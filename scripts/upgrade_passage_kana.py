"""Switch kana words in old passages to kanji once every kanji is known (lib/kana_upgrade).
Also runs automatically after each generation.

    docker compose exec -T -w /app -e PYTHONPATH=/app app python scripts/upgrade_passage_kana.py --dry-run
"""
import sys
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from lib.db import get_conn, release_conn
from lib.kana_upgrade import upgrade_passages

load_dotenv()

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    conn = get_conn()
    try:
        n = upgrade_passages(conn, dry_run=a.dry_run)
        print(f"{len(n)} token(s) {'would be ' if a.dry_run else ''}upgraded")
    finally:
        release_conn(conn)
