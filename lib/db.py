import os
import json
import psycopg2
import psycopg2.pool
from dotenv import load_dotenv

load_dotenv()

_pool = None

def _get_pool():
    global _pool
    if _pool is None:
        dsn = os.environ["DATABASE_URL"]
        if "connect_timeout" not in dsn:
            sep = "&" if "?" in dsn else "?"
            dsn = dsn + sep + "connect_timeout=10"
        # keepalives prevent Railway from silently dropping idle connections
        if "keepalives" not in dsn:
            sep = "&" if "?" in dsn else "?"
            dsn = dsn + sep + "keepalives=1&keepalives_idle=30&keepalives_interval=10&keepalives_count=5"
        _pool = psycopg2.pool.ThreadedConnectionPool(
            # A page load fires ~6 API calls at once and some hold two connections
            # (_query inside an open one, e.g. _logical_today) — at 5 the pool ran
            # out and goals/today, review/stats returned 500. Postgres allows 100.
            minconn=3, maxconn=20,
            dsn=dsn,
        )
    return _pool


def get_conn():
    pool = _get_pool()
    conn = pool.getconn()
    # Discard connections that errored out in a previous request (closed=2)
    if conn.closed:
        pool.putconn(conn, close=True)
        conn = pool.getconn()
    return conn


def release_conn(conn, *, discard=False):
    _get_pool().putconn(conn, close=discard)


def load_known_kanji(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT character FROM known_kanji ORDER BY rtk_index")
        return set(row[0] for row in cur.fetchall())


def load_recent_grammar_tags(conn, n=10):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT grammar_tags FROM passages ORDER BY generated_at DESC LIMIT %s", (n,)
        )
        rows = cur.fetchall()
    counts = {}
    for (tags,) in rows:
        if tags:
            for tag, count in tags.items():
                counts[tag] = counts.get(tag, 0) + count
    return counts


def load_added_words(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT surface FROM added_words")
        return {row[0] for row in cur.fetchall()}


def save_added_word(conn, surface):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO added_words (surface) VALUES (%s) ON CONFLICT DO NOTHING",
            (surface,)
        )
    conn.commit()


def load_seen_lemmas(conn, n=None):
    """Dictionary forms of every content word the learner has already read, across
    all passages (or the last n). The novelty floor counts against this."""
    with conn.cursor() as cur:
        if n:
            cur.execute("SELECT tokens FROM passages ORDER BY generated_at DESC LIMIT %s", (n,))
        else:
            cur.execute("SELECT tokens FROM passages")
        rows = cur.fetchall()
    SKIP_POS = {"particle", "auxiliary", "punctuation", "other"}
    lemmas = set()
    for (tokens,) in rows:
        for tok in (tokens if isinstance(tokens, list) else []):
            word = (tok.get("base") or tok.get("surface") or "").strip()
            if word and tok.get("pos", "") not in SKIP_POS and len(word) > 1:
                lemmas.add(word)
    return lemmas


def load_recent_vocab_surfaces(conn, n=5):
    """Return set of content-word surfaces seen in the last n passages (to bias toward new vocab)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT tokens FROM passages ORDER BY generated_at DESC LIMIT %s", (n,)
        )
        rows = cur.fetchall()
    SKIP_POS = {"particle", "auxiliary", "punctuation", "other"}
    surfaces = set()
    for (tokens,) in rows:
        if not tokens:
            continue
        for tok in (tokens if isinstance(tokens, list) else []):
            pos = tok.get("pos", "")
            surface = tok.get("surface", "")
            if surface and pos not in SKIP_POS and len(surface) > 1:
                surfaces.add(surface)
    return surfaces


def load_recent_passages(conn, n=3):
    """Return the last n passages as dicts with arc_episode and raw_text."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT arc_episode, raw_text FROM passages ORDER BY generated_at DESC LIMIT %s", (n,)
        )
        rows = cur.fetchall()
    return [{"arc_episode": r[0], "raw_text": r[1]} for r in rows]


def load_next_arc_episode(conn):
    """Return the next arc_episode index (0-based) to generate.

    Legacy helper — counts episodes, not takes. `pick_next_episode` in
    generate.py is the real scheduler; this remains for callers that only need
    "how far through the arc are we"."""
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(arc_episode) FROM passages WHERE arc_episode IS NOT NULL")
        row = cur.fetchone()
    last = row[0]
    return 0 if last is None else last + 1


def load_episode_history(conn):
    """Every take of every episode, oldest first.

    `read_at` is when the take was actually READ (the day it was completed in the
    passage tracker), falling back to when it was generated — the variation
    spacing rule is about reading, not generating."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.arc_episode, p.variation_profile, p.raw_text,
                   p.generated_at,
                   COALESCE(pd.completed_at, p.generated_at) AS read_at
            FROM passages p
            LEFT JOIN passage_days pd ON pd.passage_id = p.id
            WHERE p.arc_episode IS NOT NULL
            ORDER BY p.generated_at
        """)
        rows = cur.fetchall()
    return [{"id": str(r[0]), "episode": r[1], "profile": r[2], "raw_text": r[3],
             "generated_at": r[4], "read_at": r[5]} for r in rows]


def save_passage(conn, raw_text, tokens, kanji_coverage, grammar_tags,
                 title=None, sentence_breakdowns=None,
                 audio_url=None, sentence_audio_urls=None, arc_episode=None,
                 sentence_speakers=None, variation_profile=None):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO passages
              (raw_text, tokens, kanji_coverage, grammar_tags, title,
               sentence_breakdowns, audio_url, sentence_audio_urls, arc_episode,
               sentence_speakers, variation_profile)
            VALUES (%s, %s::jsonb, %s, %s::jsonb, %s, %s::jsonb, %s, %s::jsonb, %s, %s::jsonb, %s)
            RETURNING id
            """,
            (
                raw_text,
                json.dumps(tokens, ensure_ascii=False),
                list(kanji_coverage),
                json.dumps(grammar_tags),
                title,
                json.dumps(sentence_breakdowns or []),
                audio_url,
                json.dumps(sentence_audio_urls or []),
                arc_episode,
                json.dumps(sentence_speakers) if sentence_speakers else None,
                variation_profile,
            ),
        )
        passage_id = cur.fetchone()[0]
    conn.commit()
    return passage_id
