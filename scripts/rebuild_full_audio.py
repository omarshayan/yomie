"""
Rebuild each passage's full-passage track from its per-sentence clips.

The full track used to be one TTS request in the narrator's voice, so every line of
a scene script — staff included — played as シャヤ. The per-sentence clips already
carry each speaker's voice; this joins them (lib.tts.join_clips) and repoints
`audio_url`. No speech is re-synthesized: only a cached silence clip is ever made.

Usage:
    python scripts/rebuild_full_audio.py <passage_id> [<passage_id> ...]
    python scripts/rebuild_full_audio.py --all
"""
import sys
import hashlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn
from lib.tts import join_clips, AUDIO_DIR


def rebuild(conn, passage_id):
    with conn.cursor() as cur:
        cur.execute("SELECT title, sentence_audio_urls FROM passages WHERE id=%s", (passage_id,))
        row = cur.fetchone()
    if not row:
        print(f"  {passage_id}: not found")
        return
    title, urls = row
    if not urls:
        print(f"  {title}: no sentence clips, skipped")
        return
    # "/audio/<id>/s3.mp3?v=abcd1234" → static/audio/<id>/s3.mp3
    paths = [AUDIO_DIR / u.split("?")[0].removeprefix("/audio/") for u in urls]
    missing = [p.name for p in paths if not p.exists()]
    if missing:
        print(f"  {title}: missing clips {missing}, skipped")
        return
    data = join_clips([p.read_bytes() for p in paths])
    (AUDIO_DIR / str(passage_id) / "full.mp3").write_bytes(data)
    url = f"/audio/{passage_id}/full.mp3?v={hashlib.md5(data).hexdigest()[:8]}"
    with conn.cursor() as cur:
        cur.execute("UPDATE passages SET audio_url=%s WHERE id=%s", (url, passage_id))
    conn.commit()
    print(f"  {title}: {len(paths)} clips → full.mp3 ({len(data) // 1024} KB)")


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
            rebuild(conn, pid)
    finally:
        conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
