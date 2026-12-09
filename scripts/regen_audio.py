"""
Regenerate passage + per-sentence audio from stored annotated tokens.

Older passages had their audio synthesized directly from the kanji surface text,
so Google's TTS engine guessed homograph readings (方 → ほう/かた, 白んで → しらんで/
しろんで) that could disagree with the reading shown on the hover card. This
rebuilds the audio from each token's annotated `reading`, making the spoken audio
a single source of truth with the displayed reading.

Usage:
    python scripts/regen_audio.py <passage_id> [<passage_id> ...]
    python scripts/regen_audio.py --all
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.db import get_conn
from lib.tts import generate_passage_audio


def regen(conn, passage_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT raw_text, tokens, sentence_speakers, title"
            " FROM passages WHERE id=%s",
            (passage_id,),
        )
        row = cur.fetchone()
    if not row:
        print(f"  {passage_id}: not found")
        return
    raw_text, tokens, sentence_speakers, title = row
    print(f"  {passage_id} — {title}")
    audio = generate_passage_audio(
        str(passage_id), raw_text,
        sentence_speakers=sentence_speakers,
        tokens=tokens,
    )
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE passages SET audio_url=%s, sentence_audio_urls=%s::jsonb"
            " WHERE id=%s",
            (audio["audio_url"], json.dumps(audio["sentence_audio_urls"]), passage_id),
        )
    conn.commit()
    print(f"    → {len(audio['sentence_audio_urls'])} sentence clips + full.mp3 rebuilt")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)

    conn = get_conn()
    try:
        if args[0] == "--all":
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM passages ORDER BY arc_episode NULLS LAST, generated_at")
                ids = [r[0] for r in cur.fetchall()]
            print(f"Regenerating audio for {len(ids)} passage(s):")
            for pid in ids:
                regen(conn, pid)
        else:
            print(f"Regenerating audio for {len(args)} passage(s):")
            for pid in args:
                regen(conn, pid)
    finally:
        conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
