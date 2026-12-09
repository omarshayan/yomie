import sys
import os
import re
import json
from pathlib import Path
from datetime import datetime, timezone
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI, HTTPException, Request, Form, Body
from fastapi.responses import StreamingResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import psycopg2
import psycopg2.extras
from lib.db import (get_conn, release_conn, load_next_arc_episode,
                    load_episode_history)
from lib.fsrs import new_card, review as fsrs_review, preview_intervals as fsrs_preview
from lib.auth import auth_middleware, make_token, password_matches, SESSION_COOKIE, SESSION_TTL

# In cloud deploys, Google credentials come via env var as raw JSON. Materialise to a file
# at startup so the Google client library finds it via GOOGLE_APPLICATION_CREDENTIALS.
_gc_json = os.getenv("GOOGLE_CREDS_JSON")
if _gc_json:
    _gc_path = "/tmp/google-credentials.json"
    with open(_gc_path, "w") as _f:
        _f.write(_gc_json)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _gc_path

app = FastAPI()

# Gate everything except /login and a few public paths
app.middleware("http")(auth_middleware)


@app.get("/login")
def login_page():
    return FileResponse("static/login.html")


@app.post("/login")
def login_submit(password: str = Form(...)):
    if not password_matches(password):
        return RedirectResponse("/login?err=1", status_code=303)
    token = make_token()
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(
        SESSION_COOKIE, token,
        max_age=SESSION_TTL, httponly=True, samesite="lax",
        secure=os.getenv("RAILWAY_ENVIRONMENT") is not None,  # HTTPS-only in prod
    )
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/health")
def health():
    return {"ok": True}


def _query(fn, retries=1):
    """Run fn(conn) → result, retrying once on dead-connection errors."""
    for attempt in range(retries + 1):
        conn = get_conn()
        try:
            result = fn(conn)
            release_conn(conn)
            return result
        except psycopg2.OperationalError:
            release_conn(conn, discard=True)
            if attempt == retries:
                raise

# ── In-memory kanji cache (loaded once at startup) ─────────────────────────────
# kanji_data + known_kanji are static — no reason to hit Railway per request.
# Mutations (unlock/save-story/save-primitives) update the cache in-place.

_KD: list = []          # sorted by rtk_index, one dict per kanji_data row
_KK: dict = {}          # rtk_index → known_kanji dict (only unlocked kanji)
_PI: dict = {}          # rtk_index → primitive introduction description
_KCARDS: dict = {}      # character → {state, due_at, scheduled_days, reps, lapses}


def _load_kanji_cache():
    global _KD, _KK, _PI, _KCARDS
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT rtk_index, character, keyword, story, primitive_desc, alternative_kanji, stroke_count FROM kanji_data ORDER BY rtk_index")
        _KD = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT rtk_index, character, keyword, story, date_unlocked, user_primitives FROM known_kanji")
        _KK = {r["rtk_index"]: dict(r) for r in cur.fetchall()}
        # Multiple primitives can be introduced at the same rtk_index (a kanji's
        # entry may be followed by more than one `*`-block in RTK). Aggregate
        # into a single concatenated string per index for display/search; the
        # frontend treats `primitive_intro` as one searchable text blob.
        cur.execute("SELECT rtk_index, name, description FROM primitive_introductions ORDER BY rtk_index, id")
        _PI = {}
        for r in cur.fetchall():
            idx = r["rtk_index"]
            if idx in _PI:
                _PI[idx] = _PI[idx] + "\n\n" + r["description"]
            else:
                _PI[idx] = r["description"]
        cur.execute("SELECT item_key, state, due_at, last_review, scheduled_days, reps, lapses FROM cards WHERE card_type='kanji'")
        _KCARDS = {r["item_key"]: dict(r) for r in cur.fetchall()}
    release_conn(conn)


# ── Suspension: a vocab card waits for its kanji ───────────────────────────────
# A vocab card whose word contains a kanji that isn't unlocked yet is suspended in
# the Anki sense: it never comes up for review, keeps its scheduling untouched, and
# starts appearing the moment the last missing kanji is unlocked. Suspension is
# DERIVED from known_kanji rather than stored on the card, so unlocking a kanji
# needs no backfill and the two can never drift apart.
#
# `card_data.suspend_mode` overrides the derivation:
#   'never'  — study it anyway (a word read in kana, e.g. a kana-whitelisted word)
#   'always' — suspended by hand, like Anki's suspend
# Anything else (normally absent) means "decide from the kanji".
_CJK = re.compile(r'[一-鿿]')

# The same rule in SQL, so LIMIT/COUNT stay correct instead of being filtered after.
# Both mode comparisons must be null-safe: a card with no suspend_mode key would
# otherwise make the expression NULL, which reads as "not active" in a WHERE but
# also as "not inactive" in a COUNT, so suspended cards vanished from the tally.
ACTIVE_SQL = """
    (c.card_data->>'suspend_mode' IS DISTINCT FROM 'always' AND (
        c.card_type <> 'vocab'
        OR c.card_data->>'suspend_mode' IS NOT DISTINCT FROM 'never'
        OR NOT EXISTS (
            SELECT 1 FROM regexp_split_to_table(c.item_key, '') AS ch
            WHERE ch ~ '[一-鿿]'
              AND ch NOT IN (SELECT character FROM known_kanji)
        )))
"""


def _known_chars() -> set:
    return {r["character"] for r in _KK.values()}


def _my_keyword(kd: dict) -> str:
    """The keyword to show: yours (known_kanji — renamed in the kanji browser, or from
    your Anki deck) once the kanji is unlocked, else RTK's. 64 differ (慢 Arrogance vs
    RTK ridicule); the tags on word cards used to show RTK's."""
    kk = _KK.get(kd.get("rtk_index"))
    return (kk and kk.get("keyword")) or kd.get("keyword") or ""


def _kanji_info(word: str) -> list:
    """RTK tag for every kanji in the word — index and keyword whether or not it's
    unlocked, so a suspended card can still say what it's waiting for."""
    by_char = {kd["character"]: kd for kd in _KD}
    known = _known_chars()
    out = []
    for ch in word or "":
        if not _CJK.match(ch):
            continue
        kd = by_char.get(ch) or {}
        out.append({
            "character": ch,
            "rtk_index": kd.get("rtk_index"),
            "keyword": _my_keyword(kd),
            "known": ch in known,
        })
    return out


def _suspension(card: dict) -> dict:
    """{suspended, blocked (unknown kanji), suspend_mode} for one card row."""
    cd = card.get("card_data") or {}
    mode = cd.get("suspend_mode")
    kanji = _kanji_info(card.get("item_key") or "")
    blocked = [k["character"] for k in kanji if not k["known"]]
    if card.get("card_type") == "kanji":
        blocked = []
    suspended = mode == "always" or (bool(blocked) and mode != "never")
    return {"suspended": suspended, "blocked_kanji": blocked, "suspend_mode": mode or "auto"}


@app.on_event("startup")
def startup():
    _load_kanji_cache()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS daily_stats (
                date DATE PRIMARY KEY,
                active_seconds INTEGER NOT NULL DEFAULT 0,
                review_seconds INTEGER NOT NULL DEFAULT 0
            )
        """)
        # One passage completed per day. `date` is the LOGICAL day (4 AM
        # rollover, America/New_York) — the same boundary the kanji goal uses.
        # Which variation of its scene a passage is: A standard, B complication,
        # C comprehension breakdown. NULL for the original journal passages.
        cur.execute("ALTER TABLE passages ADD COLUMN IF NOT EXISTS variation_profile TEXT")
        # One accent-phrase line per sentence (lib/pitch.sentence_pitch), aligned with
        # sentence_breakdowns. NULL until generated or backfilled (scripts/fix_pitch.py).
        cur.execute("ALTER TABLE passages ADD COLUMN IF NOT EXISTS sentence_pitch JSONB")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS passage_days (
                date          DATE PRIMARY KEY,
                passage_id    UUID,
                episode_slug  TEXT,
                words_added   INTEGER NOT NULL DEFAULT 0,
                completed_at  TIMESTAMPTZ,
                override_used BOOLEAN NOT NULL DEFAULT FALSE
            )
        """)
        # One finished drill round. `score` is first-try correct out of `total`;
        # NULL for match boards, which are timed rather than scored.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS drill_rounds (
                id          SERIAL PRIMARY KEY,
                category    TEXT NOT NULL,
                mode        TEXT NOT NULL,
                subset      TEXT NOT NULL,
                score       INTEGER,
                total       INTEGER,
                finished_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # Recovery mode — see the Recovery section below.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS recovery (
                id                INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                active            BOOLEAN NOT NULL DEFAULT TRUE,
                started_on        DATE NOT NULL,
                ended_on          DATE,
                kanji_per_day     INTEGER NOT NULL DEFAULT 40,
                vocab_per_day     INTEGER NOT NULL DEFAULT 10,
                new_kanji_per_day INTEGER NOT NULL DEFAULT 0,
                last_release      DATE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS recovery_backlog (
                card_id      INTEGER PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
                card_type    TEXT NOT NULL,
                ord          INTEGER NOT NULL,
                orig_due_at  TIMESTAMPTZ,
                reps_at_hold INTEGER NOT NULL,
                released_on  DATE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS recovery_days (
                date       DATE PRIMARY KEY,
                cleared_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # The logical day: 4 AM America/New_York rollover, unless the day was started
        # early (POST /api/day/start-early). ONE definition, in SQL, used by every
        # query and by _logical_today(): day_start(d), logical_date(ts), logical_today().
        cur.execute("""
            CREATE TABLE IF NOT EXISTS early_starts (
                day        DATE PRIMARY KEY,
                started_at TIMESTAMPTZ NOT NULL
            )
        """)
        cur.execute("""
            CREATE OR REPLACE FUNCTION day_start(d DATE) RETURNS TIMESTAMPTZ AS $$
                SELECT COALESCE(
                    (SELECT started_at FROM early_starts WHERE day = d),
                    (d + INTERVAL '4 hours') AT TIME ZONE 'America/New_York')
            $$ LANGUAGE sql STABLE
        """)
        cur.execute("""
            CREATE OR REPLACE FUNCTION logical_date(ts TIMESTAMPTZ) RETURNS DATE AS $$
                SELECT COALESCE(
                    (SELECT day FROM early_starts          -- started early
                      WHERE ts >= started_at
                        AND ts < (day + INTERVAL '4 hours') AT TIME ZONE 'America/New_York'),
                    (SELECT day - 1 FROM early_starts      -- previous day extended
                      WHERE ts < started_at
                        AND ts >= (day + INTERVAL '4 hours') AT TIME ZONE 'America/New_York'),
                    ((ts AT TIME ZONE 'America/New_York') - INTERVAL '4 hours')::date)
            $$ LANGUAGE sql STABLE
        """)
        cur.execute("""
            CREATE OR REPLACE FUNCTION logical_today() RETURNS DATE AS $$
                SELECT logical_date(NOW())
            $$ LANGUAGE sql STABLE
        """)
        # Kanji tapped while reading = kanji not recognised in context. See /api/kanji/lookup.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS kanji_lookups (
                id         SERIAL PRIMARY KEY,
                character  TEXT NOT NULL,
                passage_id TEXT NOT NULL DEFAULT '',
                word       TEXT,
                day        DATE NOT NULL,
                looked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                cleared_at TIMESTAMPTZ,
                UNIQUE (character, passage_id, day)
            )
        """)
    conn.commit()
    from lib import media
    media.ensure_table(conn)
    release_conn(conn)


@app.on_event("startup")
def check_pitch_integrity():
    """Log any vocab card missing a pitch accent. Every card should have one
    (annotation always sets it and vocab_add fills it), so any hit here means a
    card slipped through and should be backfilled."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT item_key FROM cards
                WHERE card_type = 'vocab'
                  AND (card_data->>'pitch_accent') IS NULL
                  AND (card_data->'meanings'->0->>'pitch_accent') IS NULL
                ORDER BY item_key
            """)
            missing = [r[0] for r in cur.fetchall()]
        if missing:
            print(f"WARNING: {len(missing)} vocab card(s) missing pitch accent:")
            for key in missing:
                print(f"WARNING: {key} has no pitch accent")
        else:
            print("pitch integrity OK — all vocab cards have a pitch accent")
    finally:
        release_conn(conn)


@app.post("/api/stats/pulse")
def stats_pulse(body: dict):
    from datetime import date as _date
    a = max(0, int(body.get("active_seconds", 0)))
    r = max(0, int(body.get("review_seconds", 0)))
    today = _date.today()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO daily_stats (date, active_seconds, review_seconds)
            VALUES (%s, %s, %s)
            ON CONFLICT (date) DO UPDATE SET
                active_seconds = daily_stats.active_seconds + EXCLUDED.active_seconds,
                review_seconds = daily_stats.review_seconds + EXCLUDED.review_seconds
        """, (today, a, r))
    conn.commit()
    release_conn(conn)
    return {"ok": True}


@app.get("/api/stats/history")
def stats_history():
    from datetime import date as _date, timedelta
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DATE(rl.reviewed_at AT TIME ZONE 'America/New_York') AS d,
                   c.card_type,
                   COUNT(*) AS cards
            FROM review_log rl
            JOIN cards c ON c.id = rl.card_id
            GROUP BY 1, 2
        """)
        cards_by_date = {}
        for r in cur.fetchall():
            ds = str(r[0])
            ct = r[1]
            entry = cards_by_date.setdefault(ds, {"kanji": 0, "vocab": 0})
            entry[ct] = r[2]
        cur.execute("SELECT date, active_seconds, review_seconds FROM daily_stats")
        time_by_date = {str(r[0]): (r[1], r[2]) for r in cur.fetchall()}
    release_conn(conn)
    today = _date.today()
    result = []
    for i in range(364, -1, -1):
        d = str(today - timedelta(days=i))
        cards = cards_by_date.get(d, {"kanji": 0, "vocab": 0})
        a, r = time_by_date.get(d, (0, 0))
        result.append({
            "date": d,
            "cards": cards["kanji"] + cards["vocab"],
            "kanji_cards": cards["kanji"],
            "vocab_cards": cards["vocab"],
            "active_seconds": a,
            "review_seconds": r,
        })
    return result


# ── Vocab review card ──────────────────────────────────────────────────────────

class VocabAddRequest(BaseModel):
    surface: str
    reading: str
    definition: str
    base: str = ""
    base_reading: str = ""
    base_definition: str = ""
    pos: str = ""
    pitch_accent: int | None = None
    grammar_note: str = ""
    sentence_plain: str = ""
    sentence_html: str = ""
    sentence_audio_url: str = ""
    sentence_breakdown: str = ""
    kanji_entries: list = []
    passage_id: str = ""
    sentence_idx: int = -1
    # Set only when the user confirmed a same-reading card is a DIFFERENT word
    # (a homophone) — see _same_word_card.
    allow_homophone: bool = False
    # Saved from a show episode (lib/media) instead of a passage.
    media_episode: int | None = None
    media_line: int = -1


class AddMeaningRequest(BaseModel):
    card_id: int
    definition: str
    base_definition: str = ""
    reading: str = ""
    base_reading: str = ""
    pitch_accent: int | None = None
    grammar_note: str = ""
    sentence_plain: str = ""
    sentence_html: str = ""
    sentence_audio_url: str = ""
    sentence_breakdown: str = ""
    passage_id: str = ""
    sentence_idx: int = -1
    media_episode: int | None = None
    media_line: int = -1


# ── One word, one card ──────────────────────────────────────────────────────────
# The same word can reach the deck under two spellings: わたす from a passage that
# wrote it in kana, 渡す from one that wrote it in kanji (or a kana-forced token whose
# dictionary form is the kanji). UNIQUE(card_type, item_key) can't see that — the
# keys differ. A card is the SAME word when the readings match, one spelling is the
# bare kana reading, and the meanings overlap. Reading alone is not enough:
# 着く "to arrive" and つく "to turn on" (点く) share a reading and are different words.
_DEF_STOP = {"to", "a", "an", "the", "of", "be", "is", "something", "someone", "some",
             "one", "for", "in", "on", "at", "with", "and", "or", "as", "by", "it",
             "form", "verb", "noun", "polite", "humble", "honorific", "etc", "e", "g"}


def _def_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z]+", (text or "").lower()) if w not in _DEF_STOP}


def _card_reading(key: str, cd: dict) -> str:
    return cd.get("base_reading") or cd.get("reading") or key


def _card_defs(cd: dict) -> list:
    defs = [m.get("base_definition") or m.get("definition") for m in cd.get("meanings") or []]
    defs += [cd.get("base_definition"), cd.get("definition")]
    return list(dict.fromkeys(d for d in defs if d))   # de-duplicated, order kept


def _same_word_card(cur, key: str, reading: str, definitions: list):
    """An existing vocab card that is this word under its other spelling, or None."""
    if not key or not reading:
        return None
    cur.execute("""
        SELECT id, item_key, card_data FROM cards
        WHERE card_type = 'vocab' AND item_key <> %s
          AND (item_key = %s                                   -- a kana card for this word
               OR (%s = %s AND (COALESCE(NULLIF(card_data->>'base_reading', ''),
                                         NULLIF(card_data->>'reading', '')) = %s)))
    """, (key, reading, key, reading, reading))
    mine = set().union(*[_def_words(d) for d in definitions if d]) if definitions else set()
    for cid, other_key, cd in cur.fetchall():
        cd = cd or {}
        if _card_reading(other_key, cd) != reading:
            continue
        theirs = set().union(*[_def_words(d) for d in _card_defs(cd)] or [set()])
        if mine and theirs and mine & theirs:
            return {"id": cid, "item_key": other_key, "defs": _card_defs(cd)[:3]}
    return None


# ── Kana cards grow into kanji ─────────────────────────────────────────────────
# A word added while its kanji were unknown was stored in kana (わたす). Once every
# kanji of its dictionary spelling is unlocked, the card must become 渡す — the app
# is built around reading kanji, and a kana card for a readable word is a gap.
#
# The one thing the app can't derive is the kanji spelling of a kana word, so each
# kana card gets a one-time lookup stored as card_data.kanji_form (None = normally
# written in kana: それ, もう, すぐ, ください). Upgrades then happen:
#   - on every unlock (the kanji that completes a spelling upgrades its cards)
#   - right after an add (the lookup runs in the background)
#   - via POST /api/vocab/upgrade-kana (backfill)
# The card keeps its id, scheduling and review history; only its key changes. If a
# card for the kanji spelling already exists, the two are merged (_merge_vocab).
# The lookup lives in lib/kana_upgrade — passages use it too.
from lib.kana_upgrade import lookup_kanji_forms as _lookup_kanji_forms


def _merge_vocab(cur, keep_id: int, drop_id: int):
    """Fold drop into keep: meanings combined, review history re-pointed, drop deleted."""
    cur.execute("SELECT id, item_key, card_data FROM cards WHERE id IN (%s, %s)", (keep_id, drop_id))
    rows = {r[0]: r for r in cur.fetchall()}
    kd, dd = rows[keep_id][2] or {}, rows[drop_id][2] or {}
    km, dm = kd.get("meanings") or [], dd.get("meanings") or []
    seen = {(m.get("sentence_plain") or "", m.get("definition") or "") for m in km}
    # Same word, other spelling → same sense: the review card shows these as extra
    # sentences, not as a second meaning.
    kd["meanings"] = km + [{**m, "same_sense": True} for m in dm
                           if (m.get("sentence_plain") or "", m.get("definition") or "") not in seen]
    kd.setdefault("merged_from", []).append(rows[drop_id][1])
    cur.execute("UPDATE cards SET card_data = %s::jsonb WHERE id = %s",
                (json.dumps(kd, ensure_ascii=False), keep_id))
    cur.execute("UPDATE review_log SET card_id = %s WHERE card_id = %s", (keep_id, drop_id))
    cur.execute("DELETE FROM cards WHERE id = %s", (drop_id,))


def _upgrade_kana_cards(cur) -> list:
    """Switch every kana card whose kanji spelling is now fully known. Returns
    [(kana, kanji)] for what changed."""
    known = _known_chars()
    cur.execute("""
        SELECT id, item_key, reps, card_data FROM cards
        WHERE card_type = 'vocab' AND card_data->>'kanji_form' IS NOT NULL
    """)
    changed = []
    for cid, key, reps, cd in cur.fetchall():
        form = (cd or {}).get("kanji_form")
        if not form or form == key or _CJK.search(key):
            continue
        if not all(c in known for c in form if _CJK.match(c)):
            continue
        cur.execute("SELECT id, reps FROM cards WHERE card_type = 'vocab' AND item_key = %s", (form,))
        clash = cur.fetchone()
        if clash:
            # The kanji card already exists — merge, keeping whichever has more progress,
            # and make sure the survivor ends up keyed by the kanji spelling.
            keep, drop = (cid, clash[0]) if reps >= clash[1] else (clash[0], cid)
            _merge_vocab(cur, keep, drop)
            if keep != cid:
                changed.append((key, form))
                continue
            # The kana card absorbed the kanji one — re-read so the merged meanings
            # aren't overwritten by the stale copy below.
            cur.execute("SELECT card_data FROM cards WHERE id = %s", (cid,))
            cd = cur.fetchone()[0]
        cd = dict(cd or {})
        cd["kana_key"] = key
        cd["base"] = form
        cur.execute("UPDATE cards SET item_key = %s, card_data = %s::jsonb WHERE id = %s",
                    (form, json.dumps(cd, ensure_ascii=False), cid))
        changed.append((key, form))
    return changed


def _check_kana_cards(cur, only_ids=None) -> int:
    """Look up kanji_form for kana cards not yet checked. Returns how many were checked."""
    cur.execute("""
        SELECT id, item_key, card_data FROM cards
        WHERE card_type = 'vocab' AND NOT (card_data ? 'kanji_form_checked')
    """)
    todo = []
    for cid, key, cd in cur.fetchall():
        if only_ids is not None and cid not in only_ids:
            continue
        if _CJK.search(key) or re.fullmatch(r"[ァ-ヿ]+", key):   # already kanji / katakana
            continue
        todo.append({"id": cid, "kana": key,
                     "meaning": (cd or {}).get("base_definition") or (cd or {}).get("definition") or ""})
    for i in range(0, len(todo), 80):
        forms = _lookup_kanji_forms(todo[i:i + 80])
        for cid, form in forms.items():
            cur.execute("""
                UPDATE cards SET card_data = card_data || jsonb_build_object(
                    'kanji_form', %s::text, 'kanji_form_checked', true) WHERE id = %s
            """, (form, cid))
    return len(todo)


@app.post("/api/vocab/upgrade-kana")
def vocab_upgrade_kana():
    """Backfill: look up kanji spellings for unchecked kana cards, then upgrade any
    whose kanji are all known."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            checked = _check_kana_cards(cur)
            changed = _upgrade_kana_cards(cur)
        conn.commit()
    finally:
        release_conn(conn)
    return {"checked": checked, "upgraded": [{"kana": k, "kanji": f} for k, f in changed]}


def _check_new_card_async(card_key: str):
    """After an add: look up the new kana card's kanji spelling and upgrade it if the
    kanji are already known — off the request path, so adding stays instant."""
    def work():
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM cards WHERE card_type='vocab' AND item_key=%s", (card_key,))
                row = cur.fetchone()
                if row:
                    _check_kana_cards(cur, only_ids={row[0]})
                    _upgrade_kana_cards(cur)
            conn.commit()
        except Exception as e:
            print(f"[kanji_form] {card_key}: {e}")
            conn.rollback()
        finally:
            release_conn(conn)
    import threading as _th
    _th.Thread(target=work, daemon=True).start()


@app.get("/api/vocab/same-word")
def vocab_same_word(key: str, reading: str = "", definition: str = ""):
    """Is this word already in the deck under another spelling? The passage card asks
    before offering "+ Add", so a duplicate is shown as collected, not created."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            match = _same_word_card(cur, key, reading, [definition])
    finally:
        release_conn(conn)
    return {"match": match}


@app.get("/api/vocab/added")
def get_added_vocab():
    """Return {item_key: {id, defs}} so the frontend can compare a passage's
    meaning against all definitions already stored on the card and decide
    whether to offer 'add as another meaning'."""
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT id, item_key, card_data FROM cards WHERE card_type = 'vocab'")
        out = {}
        for cid, key, cd in cur.fetchall():
            cd = cd or {}
            meanings = cd.get("meanings") or []
            defs = [m.get("definition", "") for m in meanings if m.get("definition")]
            if not defs and cd.get("definition"):
                defs = [cd["definition"]]
            if cd.get("base_definition") and cd["base_definition"] not in defs:
                defs.append(cd["base_definition"])
            susp = _suspension({"item_key": key, "card_type": "vocab", "card_data": cd})
            out[key] = {"id": cid, "defs": defs,
                        "suspended": susp["suspended"], "blocked_kanji": susp["blocked_kanji"]}
    release_conn(conn)
    return out


def _fill_base_fields(base: str, surface: str, base_reading: str, base_definition: str):
    """If base differs from surface and either base field is missing, fetch from Haiku."""
    if not base or base == surface:
        return base_reading, base_definition
    if base_reading and base_definition:
        return base_reading, base_definition
    import anthropic as _ant, re as _re
    resp = _ant.Anthropic().messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=80,
        system="Reply with a JSON object only. No markdown.",
        messages=[{"role": "user", "content":
            f'Japanese word: {base}\n{{"reading":"<hiragana>","definition":"<concise English dictionary meaning>"}}'
        }],
    )
    raw = _re.sub(r'```\w*\s*', '', resp.content[0].text.strip()).strip()
    data = json.loads(raw)
    return data.get("reading", base_reading), data.get("definition", base_definition)


def _card_pitch(word: str, reading: str, fallback=None):
    """(accent, source) for a vocab card. The accent dictionary first (lib/pitch —
    the model disagreed with it on 43% of cards, and was the one wrong); only then
    the fallback (the annotator's value) or a model guess, marked 'model'."""
    from lib.pitch import word_accent
    acc = word_accent(word, reading)
    if acc is not None:
        return acc, "dict"
    if fallback is not None:
        return fallback, "model"
    return _fill_pitch(word, reading), "model"


def _fill_pitch(word: str, reading: str):
    """Model guess at a word's Tokyo pitch accent — the LAST resort, used only when
    the dictionary has no answer (see _card_pitch). Always returns an integer
    (0 = heiban) — a card must never be saved without pitch."""
    if not (word or reading):
        return 0
    import anthropic as _ant, re as _re
    try:
        resp = _ant.Anthropic().messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=40,
            system=(
                "You are a Japanese phonetics reference. Give the STANDARD "
                "Tokyo-dialect pitch accent as an integer: 0=heiban, "
                "1=atamadaka, n=drops after nth mora (count in mora). ALWAYS "
                "give an integer, never null. Reply with ONLY a JSON object "
                'like {"accent": 0}. No prose.'
            ),
            messages=[{"role": "user", "content": f"{word}（{reading}）"}],
        )
        raw = _re.sub(r'```\w*\s*', '', resp.content[0].text.strip()).strip()
        val = json.loads(raw).get("accent")
        return int(val) if val is not None else 0
    except Exception:
        return 0


@app.post("/api/vocab/add")
def vocab_add(body: VocabAddRequest):
    # ご利用 is collected as 利用 — the prefix is honorific, not part of the word.
    from lib.kanji import strip_honorific, plain_definition
    word = body.base or body.surface
    stripped, stripped_reading = strip_honorific(word, body.base_reading or body.reading, body.pos)
    if stripped != word:
        body.base, body.base_reading = stripped, stripped_reading
        body.base_definition = plain_definition(body.base_definition or body.definition)
        body.definition = plain_definition(body.definition)
    front_word = body.base if body.base else body.surface

    # Auto-fill base_reading / base_definition for inflected words
    base_reading, base_definition = _fill_base_fields(
        body.base, body.surface, body.base_reading, body.base_definition
    )

    # A card must never lack pitch accent. The token's value describes the
    # SURFACE, so it is only a fallback when the card is the surface form.
    pitch_accent, pitch_source = _card_pitch(
        front_word, base_reading or body.reading,
        body.pitch_accent if front_word == body.surface else None)

    from datetime import datetime as _dt, timezone as _tz
    first_meaning = {
        "definition": body.definition,
        "base_definition": base_definition,
        "reading": body.reading,
        "base_reading": base_reading,
        "pitch_accent": pitch_accent,
        "pitch_source": pitch_source,
        "grammar_note": body.grammar_note,
        "sentence_plain": body.sentence_plain,
        "sentence_html": body.sentence_html,
        "sentence_audio_url": body.sentence_audio_url,
        "sentence_breakdown": body.sentence_breakdown,
        "passage_id": body.passage_id,
        "sentence_idx": body.sentence_idx,
        "added_at": _dt.now(_tz.utc).isoformat(),
    }
    card_data = {
        "surface": body.surface,
        "reading": body.reading,
        "definition": body.definition,
        "base": body.base,
        "base_reading": base_reading,
        "base_definition": base_definition,
        "pos": body.pos,
        "pitch_accent": pitch_accent,
        "pitch_source": pitch_source,
        "grammar_note": body.grammar_note,
        "sentence_plain": body.sentence_plain,
        "sentence_html": body.sentence_html,
        "sentence_audio_url": body.sentence_audio_url,
        "sentence_breakdown": body.sentence_breakdown,
        # Computed here, not taken from the client: the passage view only knows the
        # kanji already unlocked, so its list silently omitted the rest.
        "kanji_entries": _kanji_info(front_word) or body.kanji_entries,
        "passage_id": body.passage_id,
        "sentence_idx": body.sentence_idx,
        "meanings": [first_meaning],
    }
    conn = get_conn()
    if body.media_episode:
        media_ctx = _media_context(conn, body.media_episode, body.media_line)
        first_meaning.update(media_ctx)
        card_data.update(media_ctx)
        # mined = asbplayer's "update last card" (⇧⌃U) finds it and adds the clip + still.
        card_data["mined"] = True
    card = new_card()
    with conn.cursor() as cur:
        # One word, one card: refuse a second spelling of a word already collected
        # unless the user said it's a different word that shares the reading.
        if not body.allow_homophone:
            dup = _same_word_card(cur, front_word, base_reading or body.reading,
                                  [base_definition, body.definition])
            if dup:
                release_conn(conn)
                raise HTTPException(status_code=409, detail={
                    "same_word": dup,
                    "message": f"Already collected as {dup['item_key']}",
                })
        cur.execute("""
            INSERT INTO cards (card_type, item_key, due_at, stability, difficulty,
                elapsed_days, scheduled_days, reps, lapses, state, last_review, step, card_data)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (card_type, item_key) DO NOTHING
            RETURNING id
        """, (
            "vocab", front_word,
            card["due_at"], card["stability"], card["difficulty"],
            card["elapsed_days"], card["scheduled_days"],
            card["reps"], card["lapses"], card["state"],
            card["last_review"], card.get("step"),
            json.dumps(card_data, ensure_ascii=False),
        ))
        row = cur.fetchone()
    conn.commit()
    release_conn(conn)
    if row is None:
        raise HTTPException(status_code=409, detail="Already added")
    if not _CJK.search(front_word):
        _check_new_card_async(front_word)
    if body.media_episode:
        from lib import media
        media.fill_card_breakdown(row[0], body.media_episode, body.media_line)
    return {"ok": True, "item_key": front_word, "card_id": row[0],
            **_suspension({"item_key": front_word, "card_type": "vocab", "card_data": card_data})}


@app.post("/api/vocab/add_meaning")
def vocab_add_meaning(body: AddMeaningRequest):
    """Append an additional meaning to an existing vocab card. If the card
    predates the meanings-array schema, backfill the array from the flat
    fields first so meaning #1 is preserved."""
    from datetime import datetime as _dt, timezone as _tz
    new_meaning = {
        "definition": body.definition,
        "base_definition": body.base_definition,
        "reading": body.reading,
        "base_reading": body.base_reading,
        "pitch_accent": body.pitch_accent,
        "grammar_note": body.grammar_note,
        "sentence_plain": body.sentence_plain,
        "sentence_html": body.sentence_html,
        "sentence_audio_url": body.sentence_audio_url,
        "sentence_breakdown": body.sentence_breakdown,
        "passage_id": body.passage_id,
        "sentence_idx": body.sentence_idx,
        "added_at": _dt.now(_tz.utc).isoformat(),
    }
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT card_data, item_key FROM cards WHERE id=%s AND card_type='vocab'",
            (body.card_id,),
        )
        row = cur.fetchone()
        if not row:
            release_conn(conn)
            raise HTTPException(status_code=404, detail="Card not found")
        cd = row[0] or {}
        new_meaning["pitch_accent"], new_meaning["pitch_source"] = _card_pitch(
            row[1], body.base_reading or body.reading, body.pitch_accent)
        meanings = cd.get("meanings") or []
        if not meanings:
            # Backfill: first meaning = the existing flat fields
            meanings = [{
                "definition": cd.get("definition", ""),
                "base_definition": cd.get("base_definition", ""),
                "reading": cd.get("reading", ""),
                "base_reading": cd.get("base_reading", ""),
                "pitch_accent": cd.get("pitch_accent"),
                "grammar_note": cd.get("grammar_note", ""),
                "sentence_plain": cd.get("sentence_plain", ""),
                "sentence_html": cd.get("sentence_html", ""),
                "sentence_audio_url": cd.get("sentence_audio_url", ""),
                "sentence_breakdown": cd.get("sentence_breakdown", ""),
                "passage_id": cd.get("passage_id", ""),
                "sentence_idx": cd.get("sentence_idx", -1),
                "added_at": None,
            }]
        if body.media_episode:
            new_meaning.update(_media_context(conn, body.media_episode, body.media_line))
            cd["mined"] = True
        meanings.append(new_meaning)
        cd["meanings"] = meanings
        cur.execute(
            "UPDATE cards SET card_data = %s::jsonb WHERE id=%s",
            (json.dumps(cd, ensure_ascii=False), body.card_id),
        )
    conn.commit()
    release_conn(conn)
    if body.media_episode:
        from lib import media
        media.fill_card_breakdown(body.card_id, body.media_episode, body.media_line)
    return {"ok": True, "card_id": body.card_id, "meaning_count": len(meanings)}


# ── Kanji story generation ─────────────────────────────────────────────────────

class GenerateStoryRequest(BaseModel):
    character: str
    keyword: str
    primitives: list[str]   # user's current primitive names
    previous_attempts: list[str] = []   # so "Try again" can produce a different angle


@app.post("/api/kanji/generate-story")
def generate_kanji_story(body: GenerateStoryRequest):
    """Ask Claude to suggest a mnemonic story using the user's primitive names."""
    import anthropic
    client = anthropic.Anthropic()

    prim_str = ", ".join(body.primitives) if body.primitives else "(none specified)"
    avoid_block = ""
    if body.previous_attempts:
        attempts_list = "\n".join(f"- {a.strip()}" for a in body.previous_attempts if a.strip())
        if attempts_list:
            avoid_block = f"""

PREVIOUS ATTEMPTS — these were already shown to the user and they hit "Try again". Produce something genuinely DIFFERENT:
- Different concrete scene/objects
- Different angle on the primitives (e.g. switch which primitive carries the action, or use a different cultural anchor)
- Different tone if it helps (more crude, more whimsical, more mythic)
{attempts_list}
"""

    prompt = f"""You're inventing a sticky mnemonic for the kanji {body.character} (keyword: "{body.keyword}").
Primitives present in this character: {prim_str}{avoid_block}

PROCESS — think this through silently before writing the final mnemonic:
1. What does the literal compound of these primitives suggest? (e.g. rice + fortune-telling → "sticky rice", since rice cakes/mochi are sticky)
2. Is there a real cultural, etymological, or everyday connection between that compound and the keyword? (e.g. mochi-pounding at Shinto shrines, sticky rice in ritual offerings, fortune cookies)
3. Build a vivid micro-scene that LEADS with the natural compound and lands on the keyword as the punchline.

OUTPUT: one sentence, max two. Vivid, specific, sticky. Output only the mnemonic — no preamble, no quotes, no labels.

GOLD-STANDARD examples (notice how each LEADS with the obvious compound):
- 明 (Bright) | sun, moon → "sun + moon = eclipse, which is really bright"
- 旦 (Nightbreak) | sun, floor → "the sun going below the horizon line — nightbreak"
- 自 (Oneself) | drop, eye → "a drop being placed onto the eye, something one does to oneself"
- 中 (In) | walking stick, mouth → "a walking stick placed IN someone's mouth, like a sword swallower"
- 旧 (Olden Times) | day, walking stick → "a day holding a walking stick — times have gotten old"
- 焦 (Jealous, hypothetical) | short, heart → "a short heart is a jealous heart"

GOOD example for THIS kind of problem (rice + fortune-telling = "sticky"):
- "Sticky rice — so clingy the fortune-teller can't shake it off her divining grains."
- "Mochi (sticky rice) pounded at a shrine, then read by the priest like tea leaves — sticky predictions."
- "Fortune-telling with sticky rice: the grains cling to the bowl in a pattern, predicting your future."

ANTI-PATTERNS — these are exactly what to AVOID:
- "A fortune teller smears rice all over her crystal ball — now her hands won't come apart." → misses the obvious "sticky RICE" compound, treats rice as a generic object
- "Bread favors growing ears of grain" → just lists primitives + keyword
- "Wood and fire combine to make a forest fire" → definitional, no scene
- "Two people walk together as companions" → abstract, no specific moment

When the primitives have a natural compound interpretation (sticky+rice, salt+water, etc.), USE IT. The challenge is then bridging that natural compound to the keyword via a vivid concrete scene — often with a real-world or cultural anchor."""

    def _try_stream(model_name):
        # No `temperature` here: anthropic SDK 1.x removed the sampling params,
        # and Opus 4.7+ rejects them server-side anyway.
        with client.messages.stream(
            model=model_name,
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}],
        ) as s:
            for text in s.text_stream:
                yield text

    def stream():
        # Try Opus first; on overload/rate-limit, fall back to Sonnet so the user
        # gets a story instead of a silent blank. Errors are surfaced as visible text.
        attempts = [
            ("claude-opus-4-7", "Opus"),
            ("claude-opus-4-7", "Opus (retry)"),
            ("claude-sonnet-4-6", "Sonnet fallback"),
        ]
        last_err = None
        for model_name, label in attempts:
            try:
                produced_anything = False
                for chunk in _try_stream(model_name):
                    produced_anything = True
                    yield chunk
                if produced_anything:
                    return  # success, done
            except Exception as e:
                last_err = e
                # Tell the user something's happening, but only mid-stream if nothing else worked yet
                continue
        # All attempts failed — surface the error to the user
        yield f"\n\n× Story generation failed after retries. ({type(last_err).__name__}: {str(last_err)[:200]})"

    return StreamingResponse(stream(), media_type="text/plain")


# ── Kanji primitives ───────────────────────────────────────────────────────────

class SavePrimitivesRequest(BaseModel):
    character: str
    primitives: list[str]


@app.post("/api/kanji/save-primitive-intro")
def save_primitive_intro(body: dict):
    """Replace ALL primitive intros for a given rtk_index with the provided
    description (single text blob). Multi-primitive cases are flattened on save —
    if you need to edit them as separate entries, the surgical migration script
    is the right tool."""
    rtk_index = body.get("rtk_index")
    description = body.get("description", "").strip()
    if not rtk_index:
        raise HTTPException(status_code=400, detail="rtk_index required")
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM primitive_introductions WHERE rtk_index = %s", (rtk_index,))
        if description:
            # Derive name from first line (matching the migration script's convention)
            name = (description.split("\n", 1)[0] or "").strip().lstrip("*").strip().lower()
            cur.execute("""
                INSERT INTO primitive_introductions (rtk_index, name, description)
                VALUES (%s, %s, %s)
            """, (rtk_index, name, description))
            _PI[rtk_index] = description
        else:
            _PI.pop(rtk_index, None)
    conn.commit()
    release_conn(conn)
    return {"ok": True}


@app.post("/api/kanji/save-primitives")
def save_primitives(body: SavePrimitivesRequest):
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE known_kanji SET user_primitives = %s::jsonb WHERE character = %s",
            (json.dumps(body.primitives), body.character),
        )
    conn.commit()
    release_conn(conn)
    kk_entry = next((kk for kk in _KK.values() if kk["character"] == body.character), None)
    if kk_entry:
        kk_entry["user_primitives"] = body.primitives
    return {"ok": True}


@app.post("/api/kanji/save-story")
def save_story(body: dict):
    character = body.get("character")
    story = body.get("story", "")
    if not character:
        raise HTTPException(status_code=400, detail="character required")
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("UPDATE known_kanji SET story = %s WHERE character = %s", (story, character))
        cur.execute("UPDATE kanji_data SET story = %s WHERE character = %s", (story, character))
    conn.commit()
    release_conn(conn)
    kk_entry = next((kk for kk in _KK.values() if kk["character"] == character), None)
    if kk_entry:
        kk_entry["story"] = story
    kd_entry = next((kd for kd in _KD if kd["character"] == character), None)
    if kd_entry:
        kd_entry["story"] = story
    return {"ok": True}


@app.post("/api/kanji/save-keyword")
def save_keyword(body: dict):
    character = body.get("character")
    keyword = body.get("keyword", "").strip()
    if not character:
        raise HTTPException(status_code=400, detail="character required")
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("UPDATE known_kanji SET keyword = %s WHERE character = %s", (keyword, character))
        cur.execute("UPDATE kanji_data SET keyword = %s WHERE character = %s", (keyword, character))
    conn.commit()
    release_conn(conn)
    kk_entry = next((kk for kk in _KK.values() if kk["character"] == character), None)
    if kk_entry:
        kk_entry["keyword"] = keyword
    kd_entry = next((kd for kd in _KD if kd["character"] == character), None)
    if kd_entry:
        kd_entry["keyword"] = keyword
    return {"ok": True}


# ── Daily passage goal ─────────────────────────────────────────────────────────
# One passage completed per day. Completion needs BOTH a real word harvest
# (>= MIN_WORDS added from that passage) and an explicit "Done adding words"
# click — reading without mining is what produced 1,386 kanji and 170 words.

MIN_WORDS = 8              # words that must be added before a passage counts
MIN_WORDS_VARIATION = 4    # …but a re-run of a scene already read is expected to
                           # be low-yield, so the gate moves rather than blocking
OVERRIDE_CAP = 2           # low-yield overrides allowed…
OVERRIDE_WINDOW_DAYS = 7   # …per rolling window


def _passage_profile(cur, passage_id):
    """Variation profile of a passage: 'A' | 'B' | 'C', or None for the original
    journal passages and anything not found."""
    if not passage_id:
        return None
    cur.execute("SELECT variation_profile FROM passages WHERE id = %s", (str(passage_id),))
    row = cur.fetchone()
    return row[0] if row else None


def _min_words_for(profile):
    """B and C are re-runs of a scene already read — most of their vocabulary is
    already in the deck, so holding them to 8 new words would block completion."""
    return MIN_WORDS_VARIATION if profile in ("B", "C") else MIN_WORDS


def _logical_today():
    """Today's logical day — 4 AM America/New_York rollover, or the next day once it
    has been started early. Defined once, in SQL (logical_today(), see startup)."""
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT logical_today()")
            return cur.fetchone()[0]
    return _query(_run)


def _words_added_today(cur, today):
    """Vocab mined from ANY passage during this logical day — the running passage
    goal, counted like kanji unlocked today. Live, so a deleted word decrements.
    Returns (count, the passage most of today's words came from)."""
    cur.execute("""
        SELECT card_data->>'passage_id', COUNT(*) FROM cards
        WHERE card_type = 'vocab'
          AND COALESCE(card_data->>'passage_id', '') <> ''
          AND logical_date((card_data->'meanings'->0->>'added_at')::timestamptz) = %s
        GROUP BY 1 ORDER BY 2 DESC
    """, (today,))
    rows = cur.fetchall()
    return sum(n for _, n in rows), (rows[0][0] if rows else None)


def _streaks(completed_dates):
    """(current, longest) over a set of completed logical dates."""
    from datetime import timedelta
    if not completed_dates:
        return 0, 0
    days = sorted(completed_dates)
    longest = run = 1
    for prev, cur_d in zip(days, days[1:]):
        run = run + 1 if cur_d - prev == timedelta(days=1) else 1
        longest = max(longest, run)
    today = _logical_today()
    # A streak stays alive until today's window closes, so anchor on today or
    # yesterday — the same forgiveness the kanji tracker's day boundary gives.
    anchor = today if today in completed_dates else today - timedelta(days=1)
    current = 0
    d = anchor
    while d in completed_dates:
        current += 1
        d -= timedelta(days=1)
    return current, longest


def _overrides_used_recently(cur, today):
    """Overrides spent in the rolling window.

    An override used on a VARIATION doesn't count — a re-run being low-yield is
    expected, not an excuse, so it must not consume the budget that exists to
    stop first reads being skipped."""
    from datetime import timedelta
    cur.execute("""
        SELECT COUNT(*) FROM passage_days pd
        LEFT JOIN passages p ON p.id = pd.passage_id
        WHERE pd.override_used = TRUE AND pd.date > %s
          AND COALESCE(p.variation_profile, 'A') = 'A'
    """, (today - timedelta(days=OVERRIDE_WINDOW_DAYS),))
    return cur.fetchone()[0]


def _carry_over_active(cur, today):
    """An unfinished passage stays the active one until it's done — it follows you
    into the next day instead of being stranded on the day it was generated.

    Without this, a passage generated on Tuesday and read on Thursday had no row
    for Thursday: the goal showed "none yet", the words added from it counted for
    nothing, and it couldn't be marked done. Only the most recent day moves, and
    only if it's incomplete; a finished day is history and stays put. The day it
    leaves behind was never completed, so no streak is affected."""
    cur.execute("SELECT 1 FROM passage_days WHERE date = %s", (today,))
    if cur.fetchone():
        return
    cur.execute("SELECT MAX(date) FROM passage_days WHERE date < %s", (today,))
    latest = cur.fetchone()[0]
    if latest:
        cur.execute("""
            UPDATE passage_days SET date = %s
            WHERE date = %s AND completed_at IS NULL AND passage_id IS NOT NULL
        """, (today, latest))


def _goal_state(cur):
    today = _logical_today()
    _carry_over_active(cur, today)
    cur.execute("""
        SELECT passage_id, episode_slug, completed_at, override_used
        FROM passage_days WHERE date = %s
    """, (today,))
    row = cur.fetchone()
    passage_id = str(row[0]) if row and row[0] else None
    profile = _passage_profile(cur, passage_id)
    min_words = _min_words_for(profile)
    words, top_passage = _words_added_today(cur, today)

    # A running goal: reaching the gate completes the day on its own — no button.
    # With no active passage today the row is created, pointing at the passage most
    # of today's words came from, so the streak still has a day to count.
    if words >= min_words and not (row and row[2]):
        from datetime import datetime, timezone
        cur.execute("""
            INSERT INTO passage_days (date, passage_id, episode_slug, words_added, completed_at)
            VALUES (%s, %s, NULL, %s, %s)
            ON CONFLICT (date) DO UPDATE SET completed_at = EXCLUDED.completed_at
        """, (today, passage_id or top_passage, words, datetime.now(timezone.utc)))
        cur.execute("""
            SELECT passage_id, episode_slug, completed_at, override_used
            FROM passage_days WHERE date = %s
        """, (today,))
        row = cur.fetchone()
        passage_id = str(row[0]) if row and row[0] else None

    if row:
        cur.execute("UPDATE passage_days SET words_added = %s WHERE date = %s", (words, today))

    cur.execute("SELECT date FROM passage_days WHERE completed_at IS NOT NULL")
    current, longest = _streaks({r[0] for r in cur.fetchall()})
    overrides = _overrides_used_recently(cur, today)

    return {
        "date": str(today),
        "passage_id": passage_id,
        "episode_slug": row[1] if row else None,
        "variation_profile": profile,
        "is_variation": profile in ("B", "C"),
        "words_added": words,
        "min_words": min_words,
        "completed": bool(row and row[2]),
        "completed_at": row[2].isoformat() if row and row[2] else None,
        "override_used": bool(row and row[3]),
        "overrides_used": overrides,
        "overrides_left": max(0, OVERRIDE_CAP - overrides),
        "can_override": overrides < OVERRIDE_CAP and bool(passage_id),
        "streak": current,
        "longest_streak": longest,
    }


# ── Drills: a daily round count and a 30-day plan ──────────────────────────────
# Daily: DRILL_DAILY_ROUNDS finished rounds, any drill.
# Plan: by DRILL_PLAN_START + DRILL_PLAN_DAYS every target below is "comfortable".
# A target is a (category, range) pair; it is comfortable once it has been passed —
# at least DRILL_PASS_SCORE of 15 first try, in a LISTENING mode — on
# DRILL_PASS_DAYS different days. Listening because that is what the counter in
# Japan demands; two separate days because one good round can be short-term memory.
# Targets are each category's broadest realistic range; dates needs three because
# no single range covers months, weekdays and きのう/あした together.
DRILL_DAILY_ROUNDS = 2
DRILL_PLAN_DAYS = 30
DRILL_PASS_SCORE = 13
DRILL_PASS_DAYS = 2
DRILL_LISTEN_MODES = ("hear", "hear-type")
DRILL_TARGETS = [
    ("numbers",  "mixed", "Numbers · mixed"),
    ("prices",   "mixed", "Prices · mixed"),
    ("counters", "1-10",  "Counters · 1–10"),
    ("time",     "five",  "Time · 5-minute"),
    ("dates",    "full",  "Dates · full dates"),
    ("dates",    "week",  "Dates · weekdays"),
    ("dates",    "rel",   "Dates · きのう / あした"),
    ("colors",   "all",   "Colours · all 16"),
]


def _drill_plan_start(cur):
    """The plan runs from the first drill round ever recorded — no hand-set date.
    After a recovery period it restarts: from the first round once recovery ended
    (passes earned before still count — only the clock starts over)."""
    cur.execute("SELECT ended_on FROM recovery WHERE id = 1 AND NOT active AND ended_on IS NOT NULL")
    row = cur.fetchone()
    if row:
        cur.execute("""SELECT MIN(finished_at) FROM drill_rounds
                       WHERE finished_at >= day_start(%s::date)""",
                    (row[0],))
    else:
        cur.execute("SELECT MIN(finished_at) FROM drill_rounds")
    first = cur.fetchone()[0]
    if not first:
        return _logical_today()
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    return (first.astimezone(ZoneInfo("America/New_York")) - timedelta(hours=4)).date()


def _drill_state(cur):
    from datetime import timedelta
    today = _logical_today()
    logical = "logical_date(finished_at)"
    cur.execute(f"SELECT COUNT(*) FROM drill_rounds WHERE {logical} = %s", (today,))
    rounds_today = cur.fetchone()[0]
    cur.execute(f"""
        SELECT category, subset, COUNT(DISTINCT {logical}), MAX(score)
        FROM drill_rounds
        WHERE mode = ANY(%s) AND score >= %s
        GROUP BY category, subset
    """, (list(DRILL_LISTEN_MODES), DRILL_PASS_SCORE))
    passed = {(c, s): (days, best) for c, s, days, best in cur.fetchall()}
    cur.execute("""
        SELECT category, subset, MAX(score) FROM drill_rounds
        WHERE mode = ANY(%s) GROUP BY category, subset
    """, (list(DRILL_LISTEN_MODES),))
    best_any = {(c, s): b for c, s, b in cur.fetchall()}
    targets = []
    for cat, subset, label in DRILL_TARGETS:
        days = passed.get((cat, subset), (0, None))[0]
        targets.append({
            "category": cat, "subset": subset, "label": label,
            "pass_days": min(days, DRILL_PASS_DAYS), "need_days": DRILL_PASS_DAYS,
            "best": best_any.get((cat, subset)),
            "comfortable": days >= DRILL_PASS_DAYS,
        })
    start = _drill_plan_start(cur)
    day = (today - start).days + 1
    done = sum(t["comfortable"] for t in targets)
    # Where you should be by now if you spread the targets evenly over the plan.
    on_pace = done >= int(len(targets) * min(day, DRILL_PLAN_DAYS) / DRILL_PLAN_DAYS)
    return {
        "rounds_today": rounds_today, "daily_rounds": DRILL_DAILY_ROUNDS,
        "plan_day": day, "plan_days": DRILL_PLAN_DAYS,
        "plan_end": str(start + timedelta(days=DRILL_PLAN_DAYS - 1)),
        "comfortable": done, "targets_total": len(targets), "on_pace": on_pace,
        "pass_score": DRILL_PASS_SCORE, "targets": targets,
        # Recovery: drills are optional and the plan has no clock or pace.
        "paused": _recovery_active(cur),
    }


class DrillRound(BaseModel):
    category: str
    mode: str
    subset: str
    score: int | None = None
    total: int | None = None


@app.post("/api/drills/round")
def drill_round(body: DrillRound):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO drill_rounds (category, mode, subset, score, total)
                VALUES (%s, %s, %s, %s, %s)
            """, (body.category, body.mode, body.subset, body.score, body.total))
            state = _drill_state(cur)
        conn.commit()
    finally:
        release_conn(conn)
    return state


@app.get("/api/drills/progress")
def drill_progress():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            state = _drill_state(cur)
    finally:
        release_conn(conn)
    return state


# ── Recovery: a backlog released a fixed share per day ─────────────────────────
# After a long break (Sep 22 – Nov 11, 2026: ~1,240 cards overdue, passing ~30%)
# the due pile isn't a review session, it's relearning — and a four-figure due
# count is a reason not to open the page. Every card overdue when recovery starts
# is HELD in recovery_backlog and released kanji_per_day / vocab_per_day at a time,
# kanji in RTK order so primitives come back before the kanji built from them.
#
# The release TOPS UP, it never adds: today's share is reduced by released cards
# still unreviewed from earlier days. A skipped day never makes the next one
# bigger — the backlog just finishes a day later.
#
# Held cards are excluded from every due count (HELD_SQL) but are NOT suspended:
# their scheduling is untouched, they simply aren't handed out yet. A released card
# gets due_at = start of today + ord seconds, so the queue (ORDER BY due_at) serves
# the share in RTK order; the original due date stays in orig_due_at.
#
# While recovery is active the goals that can't be met are switched off: the kanji
# unlock target (new_kanji_per_day, 0 = hidden), the passage word gate, drill rounds
# and the drill plan's clock. Ramp up through POST /api/recovery/settings.

HELD_SQL = """EXISTS (SELECT 1 FROM recovery_backlog rb
                      WHERE rb.card_id = c.id AND rb.released_on IS NULL)"""

LOOKUP_WINDOW_DAYS = 30
LOOKED_UP_SQL = f"""EXISTS (SELECT 1 FROM kanji_lookups kl
                      WHERE kl.character = c.item_key AND kl.cleared_at IS NULL
                        AND kl.day > CURRENT_DATE - {LOOKUP_WINDOW_DAYS})"""

_DAY_START_SQL = "day_start(logical_today())"
_DAY_END_SQL = "day_start(logical_today() + 1)"


def _start_recovery(cur, kanji_per_day=40, vocab_per_day=10):
    """Hold every card due by the end of today. Suspended cards stay as they are —
    they would never be released, and the backlog could never empty."""
    cur.execute("""
        INSERT INTO recovery (id, active, started_on, ended_on, kanji_per_day,
                              vocab_per_day, new_kanji_per_day, last_release)
        VALUES (1, TRUE, %s, NULL, %s, %s, 0, NULL)
        ON CONFLICT (id) DO UPDATE SET active = TRUE, started_on = EXCLUDED.started_on,
            ended_on = NULL, kanji_per_day = EXCLUDED.kanji_per_day,
            vocab_per_day = EXCLUDED.vocab_per_day, last_release = NULL
    """, (_logical_today(), kanji_per_day, vocab_per_day))
    cur.execute(f"""
        INSERT INTO recovery_backlog (card_id, card_type, ord, orig_due_at, reps_at_hold)
        SELECT c.id, c.card_type,
               ROW_NUMBER() OVER (PARTITION BY c.card_type ORDER BY kk.rtk_index NULLS LAST, c.id),
               c.due_at, c.reps
        FROM cards c
        LEFT JOIN known_kanji kk ON c.card_type = 'kanji' AND kk.character = c.item_key
        WHERE c.due_at < {_DAY_END_SQL} AND {ACTIVE_SQL}
        ON CONFLICT (card_id) DO NOTHING
    """)
    return cur.rowcount


def _release(cur, card_type, n):
    """Release the next n held cards of one type, in backlog order."""
    if n <= 0:
        return 0
    # Kanji looked up while reading (and not since quizzed as known) jump the queue —
    # same share, different order.
    cur.execute(f"""
        UPDATE recovery_backlog SET released_on = %s
        WHERE card_id IN (
            SELECT rb.card_id FROM recovery_backlog rb JOIN cards c ON c.id = rb.card_id
            WHERE rb.card_type = %s AND rb.released_on IS NULL AND {ACTIVE_SQL}
            ORDER BY (c.card_type = 'kanji' AND {LOOKED_UP_SQL}) DESC, rb.ord LIMIT %s)
        RETURNING card_id, ord
    """, (_logical_today(), card_type, n))
    rows = cur.fetchall()
    for card_id, ord_ in rows:
        cur.execute(f"UPDATE cards SET due_at = {_DAY_START_SQL} + %s * INTERVAL '1 second'"
                    " WHERE id = %s", (ord_, card_id))
    return len(rows)


def _top_up(cur):
    """Bring today's released share up to the daily quota. Idempotent within a day:
    cards released today count against the quota whether or not they're reviewed."""
    today = _logical_today()
    cur.execute("""
        UPDATE recovery SET last_release = %s
        WHERE id = 1 AND active AND last_release IS DISTINCT FROM %s
        RETURNING kanji_per_day, vocab_per_day
    """, (today, today))
    row = cur.fetchone()
    if not row:
        return
    for card_type, quota in (("kanji", row[0]), ("vocab", row[1])):
        cur.execute("""
            SELECT COUNT(*) FROM recovery_backlog rb JOIN cards c ON c.id = rb.card_id
            WHERE rb.card_type = %s AND rb.released_on IS NOT NULL
              AND (rb.released_on = %s OR c.reps = rb.reps_at_hold)
        """, (card_type, today))
        _release(cur, card_type, quota - cur.fetchone()[0])


def _ensure_released():
    """Run today's top-up before anything counts or serves due cards."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _top_up(cur)
        conn.commit()
    finally:
        release_conn(conn)


def _recovery_state(cur):
    """None when recovery is off; otherwise what the dock and done screen show."""
    import math
    cur.execute("""SELECT active, started_on, kanji_per_day, vocab_per_day, new_kanji_per_day
                   FROM recovery WHERE id = 1""")
    row = cur.fetchone()
    if not row or not row[0]:
        return None
    _, started_on, kpd, vpd, nkpd = row
    cur.execute("""
        SELECT rb.card_type,
               COUNT(*) FILTER (WHERE rb.released_on IS NULL),
               COUNT(*)
        FROM recovery_backlog rb GROUP BY 1
    """)
    held, total = {"kanji": 0, "vocab": 0}, {"kanji": 0, "vocab": 0}
    for t, h, n in cur.fetchall():
        held[t], total[t] = h, n
    days_left = max(math.ceil(held["kanji"] / kpd) if kpd else 0,
                    math.ceil(held["vocab"] / vpd) if vpd else 0)
    cur.execute("SELECT COUNT(*) FROM recovery_days")
    days_cleared = cur.fetchone()[0]
    # RTK countdown at new_kanji_per_day: today's unmet quota counts as today.
    rtk = {}
    if nkpd:
        cur.execute("""SELECT 2200 - COUNT(*) FILTER (WHERE rtk_index <= 2200),
                              COUNT(*) FILTER (WHERE date_unlocked >= day_start(logical_today())),
                              logical_today()
                       FROM known_kanji""")
        left, today_n, today = cur.fetchone()
        if left > 0:
            today_rest = min(left, max(0, nkpd - today_n))
            extra_days = math.ceil((left - today_rest) / nkpd)
            from datetime import timedelta
            finish = today + timedelta(days=extra_days)   # today's rest, then full days
            rtk = {"rtk_left": left, "rtk_days": extra_days + (1 if today_rest else 0),
                   "rtk_finish": str(finish)}
        else:
            rtk = {"rtk_left": 0}
    return {
        **rtk,
        "active": True,
        "started_on": str(started_on),
        "kanji_per_day": kpd, "vocab_per_day": vpd, "new_kanji_per_day": nkpd,
        "held_kanji": held["kanji"], "held_vocab": held["vocab"],
        "held": held["kanji"] + held["vocab"],
        "total": total["kanji"] + total["vocab"],
        "days_left": days_left,
        "days_cleared": days_cleared,
    }


def _recovery_active(cur):
    cur.execute("SELECT active FROM recovery WHERE id = 1")
    row = cur.fetchone()
    return bool(row and row[0])


@app.get("/api/recovery")
def recovery_status():
    _ensure_released()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            state = _recovery_state(cur)
    finally:
        release_conn(conn)
    return state or {"active": False}


class RecoverySettings(BaseModel):
    kanji_per_day: int | None = None
    vocab_per_day: int | None = None
    new_kanji_per_day: int | None = None
    active: bool | None = None


@app.post("/api/recovery/settings")
def recovery_settings(body: RecoverySettings):
    """Ramp the daily share. Takes effect at the next day's top-up — 'Do 10 more'
    (/api/recovery/extra) is the lever for right now.
    active=false ends recovery: every held card is released and the normal goals
    return, with the drill plan's clock restarting from the next round."""
    fields = {f: getattr(body, f) for f in ("kanji_per_day", "vocab_per_day", "new_kanji_per_day")
              if getattr(body, f) is not None}
    for f, v in fields.items():
        if not 0 <= v <= 500:
            raise HTTPException(status_code=400, detail=f"{f} must be 0–500")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if not _recovery_active(cur):
                raise HTTPException(status_code=409, detail="Recovery is not active")
            for f, v in fields.items():
                cur.execute(f"UPDATE recovery SET {f} = %s WHERE id = 1", (v,))
            if body.active is False:
                for t in ("kanji", "vocab"):
                    _release(cur, t, 100000)
                # Anything left was suspended since it was held — free it as-is.
                cur.execute("UPDATE recovery_backlog SET released_on = %s WHERE released_on IS NULL",
                            (_logical_today(),))
                cur.execute("UPDATE recovery SET active = FALSE, ended_on = %s WHERE id = 1",
                            (_logical_today(),))
            state = _recovery_state(cur)
        conn.commit()
    finally:
        release_conn(conn)
    return state or {"active": False}


class RecoveryExtra(BaseModel):
    card_type: str = "kanji"
    n: int = 10


@app.post("/api/recovery/extra")
def recovery_extra(body: RecoveryExtra):
    """'Do 10 more' — release a few beyond today's share, on request only. They are
    released today, so they never shrink or grow tomorrow's share once reviewed."""
    if body.card_type not in ("kanji", "vocab") or not 1 <= body.n <= 100:
        raise HTTPException(status_code=400, detail="card_type kanji|vocab, n 1–100")
    _ensure_released()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if not _recovery_active(cur):
                raise HTTPException(status_code=409, detail="Recovery is not active")
            released = _release(cur, body.card_type, body.n)
            state = _recovery_state(cur)
        conn.commit()
    finally:
        release_conn(conn)
    return {"released": released, "recovery": state}


class RecoveryPull(BaseModel):
    character: str


@app.post("/api/recovery/pull")
def recovery_pull(body: RecoveryPull):
    """Bring one held kanji into today's reviews — a kanji met in a passage is the
    one worth relearning now. Released today, so it's on top of today's share and
    never shrinks tomorrow's; due now, so it comes after the share in the queue."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE recovery_backlog rb SET released_on = %s
                FROM cards c
                WHERE c.id = rb.card_id AND c.card_type = 'kanji' AND c.item_key = %s
                  AND rb.released_on IS NULL
                RETURNING rb.card_id
            """, (_logical_today(), body.character))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=409, detail="Not in the recovery backlog")
            cur.execute("UPDATE cards SET due_at = NOW() WHERE id = %s", (row[0],))
        conn.commit()
    finally:
        release_conn(conn)
    return {"ok": True, "card_id": row[0]}


# ── Starting the day early ────────────────────────────────
# Between midnight and the 4 AM rollover the logical day is still "yesterday". Up
# early and wanting to start: POST /api/day/start-early makes the new day begin NOW
# — logical_today() moves forward, its recovery share releases, and reviews done
# from here on count toward it. One-way: there's no un-starting a day.

_CAN_START_EARLY_SQL = """logical_today() < (NOW() AT TIME ZONE 'America/New_York')::date"""


@app.get("/api/day")
def day_status():
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(f"""SELECT logical_today(), {_CAN_START_EARLY_SQL},
                                   EXISTS (SELECT 1 FROM early_starts WHERE day = logical_today())""")
            d, can, early = cur.fetchone()
            return {"date": str(d), "can_start_early": can, "started_early": early}
    return _query(_run)


@app.post("/api/day/start-early")
def day_start_early():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_CAN_START_EARLY_SQL}")
            if not cur.fetchone()[0]:
                raise HTTPException(status_code=409, detail="Only between midnight and 4 AM")
            # The day being left counts as cleared if it's 95% done — a card or two
            # carried into the new day shouldn't cost a 400-review day its place.
            if _recovery_active(cur):
                cur.execute(f"""
                    SELECT (SELECT COUNT(*) FROM review_log
                             WHERE reviewed_at >= day_start(logical_today())),
                           (SELECT COUNT(*) FROM cards c
                             WHERE c.due_at < day_start(logical_today() + 1)
                               AND {ACTIVE_SQL} AND NOT {HELD_SQL})""")
                done, left = cur.fetchone()
                if done > 0 and left <= 0.05 * (done + left):
                    cur.execute("""INSERT INTO recovery_days (date) VALUES (logical_today())
                                   ON CONFLICT DO NOTHING""")
            cur.execute("""INSERT INTO early_starts (day, started_at)
                           VALUES ((NOW() AT TIME ZONE 'America/New_York')::date, NOW())
                           ON CONFLICT (day) DO UPDATE
                           SET started_at = LEAST(early_starts.started_at, EXCLUDED.started_at)""")
        conn.commit()
    finally:
        release_conn(conn)
    _ensure_released()                     # the new day's share, right away
    return day_status()


@app.get("/api/goals/today")
def goals_today():
    """Everything the always-visible goal dock shows, in one cheap call.

    Counts only — the kanji target lives in static/goal.js (Goal.KANJI_DAILY_GOAL)
    beside the day boundary; the passage target varies by profile, so it comes
    from _goal_state. Same 4 AM America/New_York logical day as every tracker.

    During recovery, `recovery` carries the backlog state and the dock shows only
    what can be met: today's released share and, once ramped, new kanji."""
    _ensure_released()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            passage = _goal_state(cur)
            today = _logical_today()
            cur.execute(f"""
                SELECT
                  (SELECT COUNT(*) FROM known_kanji
                    WHERE date_unlocked >= day_start(%(d)s)
                      AND date_unlocked <  day_start(%(d)s + 1)),
                  (SELECT COUNT(*) FROM review_log
                    WHERE reviewed_at >= day_start(%(d)s)
                      AND reviewed_at <  day_start(%(d)s + 1)),
                  (SELECT COUNT(*) FROM cards c
                    WHERE c.due_at < day_start(%(d)s + 1)
                      AND {ACTIVE_SQL} AND NOT {HELD_SQL})
            """, {"d": today})
            kanji_today, reviews_done, reviews_due = cur.fetchone()
            cur.execute(f"SELECT {_CAN_START_EARLY_SQL}")
            can_start_early = cur.fetchone()[0]
            drills = _drill_state(cur)
            recovery = _recovery_state(cur)
            # A day is banked the moment its share is cleared. Never un-banked.
            if recovery and reviews_due == 0 and reviews_done > 0:
                cur.execute("INSERT INTO recovery_days (date) VALUES (%s) ON CONFLICT DO NOTHING",
                            (today,))
                if cur.rowcount:
                    recovery["days_cleared"] += 1
        conn.commit()
    finally:
        release_conn(conn)
    return {
        "date": passage["date"],
        "can_start_early": can_start_early,
        "kanji_today": kanji_today,
        "reviews_done": reviews_done,
        "reviews_due": reviews_due,
        "recovery": recovery,
        "drills": {k: drills[k] for k in (
            "rounds_today", "daily_rounds", "comfortable", "targets_total",
            "plan_day", "plan_days", "on_pace", "paused")},
        "passage": {k: passage[k] for k in (
            "passage_id", "words_added", "min_words", "completed",
            "override_used", "streak", "is_variation")},
    }


@app.get("/api/passage-goal/status")
def passage_goal_status():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            state = _goal_state(cur)
            # The word gate is off during recovery, so the passage view drops its
            # low-yield escape hatch too.
            state["recovery"] = _recovery_active(cur)
        conn.commit()
    finally:
        release_conn(conn)
    return state


@app.post("/api/passage-goal/override")
def passage_goal_override():
    """Low-yield escape hatch: completes the day and preserves the streak when a
    passage genuinely has fewer than MIN_WORDS unknown words. Capped so it can't
    quietly become the default path."""
    from datetime import datetime, timezone
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            state = _goal_state(cur)
            if not state["passage_id"]:
                conn.commit()
                raise HTTPException(status_code=400, detail="No passage for today yet")
            if state["completed"]:
                conn.commit()
                return state
            if state["overrides_used"] >= OVERRIDE_CAP:
                conn.commit()
                raise HTTPException(
                    status_code=409,
                    detail=f"Low-yield override already used {state['overrides_used']} times in the "
                           f"last {OVERRIDE_WINDOW_DAYS} days — add {state['min_words']} words to complete today",
                )
            cur.execute("""
                UPDATE passage_days SET completed_at = %s, override_used = TRUE WHERE date = %s
            """, (datetime.now(timezone.utc), _logical_today()))
            state = _goal_state(cur)
        conn.commit()
    finally:
        release_conn(conn)
    return state


# ── Listening: passages back to back, each announced in English ────────────────
# One file per passage — the English intro, a pause, then the full passage — written
# to disk and served by StaticFiles. A single continuous file (not intro + passage
# as two plays) halves the track changes a locked phone has to survive, and a static
# file gets Range support, which iOS needs to stream audio at all.
LISTEN_GAP_MS = 900


def _listen_intro_text(title: str, arc_episode, eps: list) -> str:
    """ "Ep. 11 — Izakaya" → "Episode 11: Izakaya. At an izakaya: drinks first, …" """
    m = re.match(r"Ep\.\s*(\d+)([A-C]?)\s*[—-]\s*(.+)", title or "")
    if not m:
        return title or "Passage"
    num, take, name = m.groups()
    # Titles now carry a variation as "(take B)" at the end rather than "Ep. 5B".
    tail = re.search(r"\s*\(take ([A-C])\)\s*$", name)
    if tail:
        take, name = tail.group(1), name[:tail.start()]
    text = f"Episode {num}" + (f", take {take}" if take else "") + f": {name}."
    # The scene line only when this passage really is that scene — the early journal
    # passages share episode numbers with scenes they aren't.
    if arc_episode is not None and 0 <= arc_episode < len(eps):
        ep = eps[arc_episode]
        if ep.get("slug", "").replace("_", " ").lower() == name.strip().lower():
            text += f" {ep.get('situation', '').rstrip('.')}."
    return text


@app.get("/api/listen/tracks")
def listen_tracks(ids: str):
    """Build (or reuse) the listening file for each passage id, in the order given."""
    import hashlib
    from lib.tts import synthesize_english, silence_mp3, AUDIO_DIR
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from generate import ARC_EPISODES
    wanted = [i for i in ids.split(",") if i]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, title, arc_episode, audio_url FROM passages WHERE id::text = ANY(%s)",
                        (wanted,))
            rows = {str(r[0]): r for r in cur.fetchall()}
    finally:
        release_conn(conn)
    out = []
    for pid in wanted:
        if pid not in rows:
            continue
        _, title, arc_ep, audio_url = rows[pid]
        full = AUDIO_DIR / pid / "full.mp3"
        if not audio_url or not full.exists():
            continue
        intro = _listen_intro_text(title, arc_ep, ARC_EPISODES)
        ih = hashlib.md5(intro.encode()).hexdigest()[:10]
        intro_path = AUDIO_DIR / "_intros" / f"{ih}.mp3"
        if not intro_path.exists():
            intro_path.parent.mkdir(parents=True, exist_ok=True)
            intro_path.write_bytes(synthesize_english(intro))
        body = full.read_bytes()
        data = intro_path.read_bytes() + silence_mp3(LISTEN_GAP_MS) + body
        path = AUDIO_DIR / pid / "listen.mp3"
        if not path.exists() or path.read_bytes() != data:
            path.write_bytes(data)
        out.append({
            "id": pid, "title": title, "intro": intro,
            "url": f"/audio/{pid}/listen.mp3?v={hashlib.md5(data).hexdigest()[:8]}",
            "plain_url": audio_url,          # the passage alone, for "no intro"
        })
    return {"tracks": out}


def _next_passage_number():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM passages")
            return cur.fetchone()[0] + 1
    finally:
        release_conn(conn)


@app.get("/api/arc/status")
def arc_status():
    """What the scheduler would serve next — an unseen episode, or a variation
    that has aged past the spacing rule. `available: false` means nothing is due
    yet, and `reason` says why."""
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from generate import ARC_EPISODES, pick_next_episode, VARIATION_PROFILE_DESC
    conn = get_conn()
    try:
        history = load_episode_history(conn)
    finally:
        release_conn(conn)
    next_ep, profile, previous, reason = pick_next_episode(history)
    if next_ep is None:
        return {"complete": False, "available": False, "reason": reason,
                "total": len(ARC_EPISODES)}
    ep = ARC_EPISODES[next_ep]
    return {
        "complete": False,
        "available": True,
        "reason": reason,
        "next_episode": next_ep,
        # What the passage will actually be called — passages are numbered by
        # reading order, not by the scene's position in the itinerary.
        "display_number": _next_passage_number(),
        "slug": ep["slug"],
        "scene": ep["situation"],
        "can_do": ep["can_do"],
        "register_mode": ep["register_mode"],
        "target_turns": ep["target_turns"],
        "variation_profile": profile,
        "variation_label": VARIATION_PROFILE_DESC[profile][0],
        "take": len(previous) + 1,
        "variation_count": ep["variation_count"],
        "total": len(ARC_EPISODES),
    }


import threading, time

_GEN_STATE = {
    "running": False,
    "stage": None,
    "started_at": None,
    "episode": None,
    "episode_index": None,
    "passage_id": None,
    "error": None,
    "log": "",
}
_GEN_LOCK = threading.Lock()


def _record_passage_day(passage_id, episode_slug):
    """Point today's goal row at the passage that was just generated. One active
    passage per day — a replace repoints the row instead of queueing a second."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO passage_days (date, passage_id, episode_slug, words_added)
                VALUES (%s, %s, %s, 0)
                ON CONFLICT (date) DO UPDATE SET
                    passage_id   = EXCLUDED.passage_id,
                    episode_slug = EXCLUDED.episode_slug,
                    words_added  = 0
            """, (_logical_today(), passage_id, episode_slug))
        conn.commit()
    finally:
        release_conn(conn)


def _run_generation(episode=None):
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import importlib, generate as gen_mod, io, contextlib, traceback
    importlib.reload(gen_mod)
    gen_mod._stage_cb = lambda s: _GEN_STATE.update(stage=s)

    class Tee:
        def __init__(self, *streams): self.streams = streams
        def write(self, s):
            for st in self.streams:
                try: st.write(s)
                except Exception: pass
            _GEN_STATE["log"] = (_GEN_STATE.get("log") or "") + s
            return len(s)
        def flush(self):
            for st in self.streams:
                try: st.flush()
                except Exception: pass

    tee = Tee(sys.stdout)
    try:
        _GEN_STATE["stage"] = "Loading"
        with contextlib.redirect_stdout(tee):
            passage_id = gen_mod.run(episode=episode)
        if passage_id:
            _GEN_STATE["passage_id"] = passage_id
            _GEN_STATE["stage"] = "Done"
            ep_idx = _GEN_STATE.get("episode_index")
            slug = (gen_mod.ARC_EPISODES[ep_idx]["slug"]
                    if ep_idx is not None and ep_idx < len(gen_mod.ARC_EPISODES) else None)
            _record_passage_day(passage_id, slug)
        else:
            # Extract the most useful line from the captured log
            log = _GEN_STATE.get("log") or ""
            tail = [ln for ln in log.splitlines() if ln.strip()][-5:]
            _GEN_STATE["error"] = "Aborted — last output:\n" + "\n".join(tail)
    except Exception as e:
        _GEN_STATE["error"] = f"{type(e).__name__}: {e}\n\n{traceback.format_exc()[-800:]}"
    finally:
        _GEN_STATE["running"] = False


@app.post("/api/generate")
def generate_next(body: dict = Body(default=None)):
    """Generate the next episode.

    ONE ACTIVE PASSAGE AT A TIME. If today's passage is still incomplete this
    returns 409 with `needs_confirm`; posting again with {"replace": true}
    regenerates the SAME episode and repoints today's row at the new passage.
    Passages are never queued — an unread backlog is what stalled this before."""
    replace = bool((body or {}).get("replace"))
    with _GEN_LOCK:
        if _GEN_STATE["running"]:
            return {"already_running": True, **_GEN_STATE}

        _conn = get_conn()
        try:
            with _conn.cursor() as cur:
                # An unfinished passage from an earlier day is still the active one.
                _carry_over_active(cur, _logical_today())
                cur.execute("""
                    SELECT passage_id, episode_slug, completed_at
                    FROM passage_days WHERE date = %s
                """, (_logical_today(),))
                today_row = cur.fetchone()
            _conn.commit()
            active = today_row and today_row[0] and today_row[2] is None
            episode_arg = None
            if active:
                if not replace:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "needs_confirm": True,
                            "message": "Today's passage isn't finished. Generating a new one "
                                       "replaces it — it will not be queued.",
                            "passage_id": str(today_row[0]),
                            "episode_slug": today_row[1],
                        },
                    )
                # Regenerate the same episode rather than advancing the arc.
                with _conn.cursor() as cur:
                    cur.execute("SELECT arc_episode FROM passages WHERE id = %s", (today_row[0],))
                    r = cur.fetchone()
                episode_arg = r[0] if r and r[0] is not None else None
            if episode_arg is not None:
                next_ep = episode_arg
            else:
                sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
                from generate import pick_next_episode as _pick
                picked, _prof, _prev, _reason = _pick(load_episode_history(_conn))
                if picked is None:
                    raise HTTPException(status_code=409, detail={
                        "nothing_due": True, "message": _reason})
                next_ep = picked
        finally:
            release_conn(_conn)

        _GEN_STATE.update(
            running=True,
            stage="Loading",
            started_at=time.time(),
            episode=next_ep + 1,
            episode_index=next_ep,
            passage_id=None,
            error=None,
            log="",
        )
    threading.Thread(target=_run_generation, kwargs={"episode": episode_arg}, daemon=True).start()
    return {"started": True, **_GEN_STATE}


@app.get("/api/generate/status")
def generate_status():
    s = dict(_GEN_STATE)
    if s["started_at"]:
        s["elapsed_seconds"] = int(time.time() - s["started_at"])
    # A show episode being prepared is also work a deploy would kill.
    from lib import media
    s["media_running"] = media.SHOW_STATE["running"]
    return s


@app.get("/api/passages")
def list_passages():
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, raw_text, generated_at, kanji_coverage, title, audio_url
            FROM passages
            ORDER BY generated_at DESC
        """)
        rows = cur.fetchall()
    release_conn(conn)
    return [dict(r) for r in rows]


@app.get("/api/kanji")
def get_kanji():
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT character, rtk_index, keyword FROM known_kanji")
        rows = cur.fetchall()
    release_conn(conn)
    return {char: {"rtk_index": idx, "keyword": kw} for char, idx, kw in rows}


@app.get("/api/kanji/tags")
def kanji_tags():
    """RTK index + keyword for EVERY kanji, with whether it's unlocked. The passage
    and vocab views need to label a kanji they can't assume is known — a kana-forced
    word's dictionary form, or a word suspended while it waits for one."""
    known = _known_chars()
    return {kd["character"]: {"rtk_index": kd["rtk_index"], "keyword": _my_keyword(kd),
                              "known": kd["character"] in known}
            for kd in _KD}


@app.get("/api/passages/{passage_id}")
def get_passage(passage_id: str):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, raw_text, tokens, generated_at, kanji_coverage, grammar_tags,
                   title, sentence_breakdowns, audio_url, sentence_audio_urls,
                   sentence_speakers, sentence_pitch
            FROM passages WHERE id = %s
        """, (passage_id,))
        row = cur.fetchone()
    release_conn(conn)
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    return dict(row)


# ── Review (FSRS) ──────────────────────────────────────────────────────────────

class RateRequest(BaseModel):
    card_id: int
    rating: int  # 1=Again, 2=Hard, 3=Good, 4=Easy


@app.get("/api/vocab/list")
def vocab_list():
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, item_key, state, due_at, reps, lapses, scheduled_days, card_data,
                   'vocab' AS card_type
            FROM cards WHERE card_type = 'vocab'
            ORDER BY id DESC
        """)
        rows = cur.fetchall()
    release_conn(conn)
    held = _held_keys("vocab")
    out = []
    for r in rows:
        d = dict(r)
        d["kanji"] = _kanji_info(d["item_key"])
        d.update(_suspension(d))
        d["held"] = d["item_key"] in held
        out.append(d)
    return out


class SuspendRequest(BaseModel):
    card_id: int
    mode: str = "auto"          # auto | never (study anyway) | always (suspend by hand)


@app.post("/api/vocab/suspend")
def vocab_suspend(body: SuspendRequest):
    """Override a card's suspension. 'auto' hands it back to the kanji rule."""
    if body.mode not in ("auto", "never", "always"):
        raise HTTPException(status_code=400, detail="mode must be auto, never or always")
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT id, item_key, card_data, card_type FROM cards"
                    " WHERE id=%s AND card_type='vocab'", (body.card_id,))
        row = cur.fetchone()
        if not row:
            release_conn(conn)
            raise HTTPException(status_code=404, detail="Card not found")
        cd = row["card_data"] or {}
        if body.mode == "auto":
            cd.pop("suspend_mode", None)
        else:
            cd["suspend_mode"] = body.mode
        cur.execute("UPDATE cards SET card_data = %s::jsonb WHERE id=%s",
                    (json.dumps(cd, ensure_ascii=False), body.card_id))
    conn.commit()
    release_conn(conn)
    return {"ok": True, **_suspension({**dict(row), "card_data": cd})}


@app.delete("/api/vocab/delete/{card_id}")
def vocab_delete(card_id: int):
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM review_log WHERE card_id = %s", (card_id,))
        cur.execute("DELETE FROM cards WHERE id = %s AND card_type = 'vocab'", (card_id,))
    conn.commit()
    release_conn(conn)
    return {"ok": True}


@app.post("/api/vocab/fix-bases")
def vocab_fix_bases():
    """Batch-fix cards where surface != base: write base_reading + base_definition."""
    import anthropic as _ant, re as _re
    ai = _ant.Anthropic()

    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT id, item_key, card_data FROM cards WHERE card_type = 'vocab'")
        cards = [dict(r) for r in cur.fetchall()]

    # Collect cards that need fixing
    to_fix = []
    for card in cards:
        cd = card["card_data"] or {}
        base = cd.get("base", "")
        surface = cd.get("surface", card["item_key"])
        if base and base != surface:
            to_fix.append((card, cd, base))

    if not to_fix:
        release_conn(conn)
        return {"fixed": 0}

    # Single batched call — one entry per word
    word_list = "\n".join(f"{i+1}. {base}" for i, (_, _, base) in enumerate(to_fix))
    resp = ai.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=400,
        system="Reply with a JSON array only. No markdown, no explanation.",
        messages=[{"role": "user", "content":
            f"For each Japanese word give hiragana reading and concise English dictionary definition.\n"
            f"{word_list}\n\n"
            f'Return exactly: [{{"reading":"...","definition":"..."}}, ...]'
        }],
    )
    raw = resp.content[0].text.strip()
    raw = _re.sub(r'```\w*\s*', '', raw).strip()
    results = json.loads(raw)

    fixed = 0
    for i, (card, cd, base) in enumerate(to_fix):
        if i >= len(results):
            break
        cd["base_reading"]    = results[i].get("reading", "")
        cd["base_definition"] = results[i].get("definition", "")
        with conn.cursor() as cur:
            cur.execute("UPDATE cards SET card_data = %s::jsonb WHERE id = %s",
                        (json.dumps(cd, ensure_ascii=False), card["id"]))
        fixed += 1

    conn.commit()
    release_conn(conn)
    return {"fixed": fixed}


@app.delete("/api/vocab/delete-all")
def vocab_delete_all():
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM review_log WHERE card_id IN (SELECT id FROM cards WHERE card_type = 'vocab')")
        cur.execute("DELETE FROM cards WHERE card_type = 'vocab'")
    conn.commit()
    release_conn(conn)
    return {"ok": True}


@app.get("/api/review/due")
def get_due_cards(limit: int = 50, card_type: str = ""):
    """Return cards due for review, sorted by most overdue first. Cards held in the
    recovery backlog are not due until released."""
    _ensure_released()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT c.id, c.card_type, c.item_key, c.due_at, c.state,
                   c.stability, c.difficulty, c.reps, c.lapses, c.step,
                   c.scheduled_days, c.elapsed_days, c.last_review,
                   c.card_data,
                   kk.keyword, kk.story, kk.rtk_index, kk.user_primitives,
                   kd.story AS rtk_story, kd.primitive_desc, kd.keyword AS rtk_keyword,
                   kd.alternative_kanji, kd.stroke_count
            FROM cards c
            LEFT JOIN known_kanji kk ON c.card_type = 'kanji' AND kk.character = c.item_key
            LEFT JOIN kanji_data kd ON c.card_type = 'kanji' AND kd.character = c.item_key
            WHERE c.due_at < day_start(logical_today() + 1)
            AND (%s = '' OR c.card_type = %s)
            AND """ + ACTIVE_SQL + """
            AND NOT """ + HELD_SQL + """
            ORDER BY c.due_at ASC
            LIMIT %s
        """, (card_type, card_type, limit,))
        rows = cur.fetchall()
    release_conn(conn)
    out = []
    for r in rows:
        d = dict(r)
        # Compute what each rating would schedule next, for the UI button labels
        try:
            d["preview_intervals"] = fsrs_preview(d)
        except Exception:
            d["preview_intervals"] = {1: "?", 2: "?", 3: "?", 4: "?"}
        # RTK tags come from the live kanji data, not from whatever was stored when
        # the card was added (which only ever held the then-known kanji).
        if d["card_type"] == "vocab":
            d["kanji"] = _kanji_info(d["item_key"])
        out.append(d)
    return out


@app.get("/api/review/forecast")
def review_forecast(card_type: str = "", days: int = 30, optimistic: bool = True):
    """Forecast cards due per day. With optimistic=True (default), assumes today's
    cards all get rated Good and shows the resulting projection for FUTURE days.
    Today's bucket still shows the actual current workload (sum of all overdue+due-today)."""
    from datetime import datetime, timezone, timedelta as _td

    from zoneinfo import ZoneInfo
    ny = ZoneInfo("America/New_York")
    now_local = datetime.now(ny)
    today = now_local.date()
    # End-of-today = 4am next day NY local
    eod_local = (now_local - _td(hours=4)).replace(hour=4, minute=0, second=0, microsecond=0) + _td(days=1)
    end_of_today_utc = eod_local.astimezone(timezone.utc)

    # Held recovery cards are left out: they come up at the daily share, not on
    # their stale due dates, so counting them would put the whole backlog on today.
    _ensure_released()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT c.id, c.card_type, c.due_at, c.last_review, c.stability, c.difficulty,
                   c.state, c.reps, c.lapses, c.step, c.elapsed_days, c.scheduled_days
            FROM cards c
            WHERE (%s = '' OR c.card_type = %s)
            AND """ + ACTIVE_SQL + """
            AND NOT """ + HELD_SQL + """
        """, (card_type, card_type))
        rows = [dict(r) for r in cur.fetchall()]
    release_conn(conn)

    # First: today's actual workload — every card due before end-of-today,
    # including overdue from past days. This is what we want to display for today.
    today_load = sum(1 for c in rows if c["due_at"] and c["due_at"] < end_of_today_utc)

    # Optimistic simulation: today's cards all get a "Good" rating and move forward.
    # This only affects how future days are projected — today stays at today_load.
    if optimistic:
        for c in rows:
            if c["due_at"] and c["due_at"] < end_of_today_utc:
                try:
                    updated, _ = fsrs_review(c, 3)
                    new_due = updated.get("due_at")
                    if isinstance(new_due, str):
                        new_due = datetime.fromisoformat(new_due.replace("Z", "+00:00"))
                    c["due_at"] = new_due
                except Exception:
                    pass

    # Bucket every card by its (possibly simulated) NY-local date
    by_date = {}
    for c in rows:
        if not c["due_at"]:
            continue
        local_date = c["due_at"].astimezone(ny).date()
        ds = str(local_date)
        by_date[ds] = by_date.get(ds, 0) + 1

    forecast = []
    for offset in range(0, days + 1):
        d = today + _td(days=offset)
        ds = str(d)
        n = by_date.get(ds, 0)
        forecast.append({"date": ds, "count": n, "offset": offset})

    # Override today's count with the actual current workload
    if forecast:
        forecast[0]["count"] = today_load

    return {"forecast": forecast, "card_type": card_type or "all", "optimistic": optimistic}


@app.get("/api/review/stats")
def review_stats():
    # Due counts exclude suspended cards — they are what the review screen will
    # actually hand you — so do held recovery cards. Totals still count every card.
    _ensure_released()
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("""
                WITH c AS (SELECT *, """ + ACTIVE_SQL + """ AS active, """ + HELD_SQL + """ AS held FROM cards c),
                due AS (SELECT *, due_at < day_start(logical_today() + 1) AS is_due FROM c)
                SELECT
                    COUNT(*) FILTER (WHERE is_due AND active AND NOT held) AS due_now,
                    COUNT(*) FILTER (WHERE is_due AND active AND NOT held AND card_type = 'kanji') AS kanji_due,
                    COUNT(*) FILTER (WHERE is_due AND active AND NOT held AND card_type = 'vocab') AS vocab_due,
                    COUNT(*) FILTER (WHERE state = 'review') AS mature,
                    COUNT(*) FILTER (WHERE state = 'learning') AS learning,
                    COUNT(*) FILTER (WHERE card_type = 'kanji') AS kanji_total,
                    COUNT(*) FILTER (WHERE card_type = 'vocab') AS vocab_total,
                    COUNT(*) FILTER (WHERE NOT active) AS suspended
                FROM due
            """)
            return cur.fetchone()
    row = _query(_run)
    return {
        "due_now": row[0],
        "kanji_due": row[1],
        "vocab_due": row[2],
        "mature": row[3],
        "learning": row[4],
        "kanji_total": row[5],
        "vocab_total": row[6],
        "suspended": row[7],
    }


@app.post("/api/review/rate")
def rate_card(body: RateRequest):
    if body.rating not in (1, 2, 3, 4):
        raise HTTPException(status_code=400, detail="Rating must be 1-4")

    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM cards WHERE id = %s", (body.card_id,))
        row = cur.fetchone()
    if not row:
        release_conn(conn)
        raise HTTPException(status_code=404, detail="Card not found")

    card_dict = dict(row)
    # Normalise column names to fsrs field names
    card_dict["due_at"] = card_dict.pop("due_at", None) or card_dict.get("due_at")

    # Save state before rating so the client can undo
    previous_state = {k: card_dict[k] for k in (
        "due_at", "stability", "difficulty", "elapsed_days", "scheduled_days",
        "reps", "lapses", "state", "last_review", "step",
    ) if k in card_dict}

    updated, log = fsrs_review(card_dict, body.rating)

    with conn.cursor() as cur:
        cur.execute("""
            UPDATE cards SET
                due_at = %s, stability = %s, difficulty = %s,
                elapsed_days = %s, scheduled_days = %s,
                reps = %s, lapses = %s, state = %s,
                last_review = %s, step = %s,
                card_data = CASE WHEN card_data IS NULL THEN NULL
                                 ELSE card_data - 'buried_on' END
            WHERE id = %s
        """, (
            updated["due_at"], updated["stability"], updated["difficulty"],
            updated["elapsed_days"], updated["scheduled_days"],
            updated["reps"], updated["lapses"], updated["state"],
            updated["last_review"], updated.get("step"),
            body.card_id,
        ))
        cur.execute("""
            INSERT INTO review_log (card_id, rating, state_before, state_after,
                stability, difficulty, scheduled_days)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            body.card_id, log["rating"], log["state_before"], log["state_after"],
            log["stability"], log["difficulty"], log["scheduled_days"],
        ))
    conn.commit()
    release_conn(conn)
    # Update kanji card cache so the browser maturity colors stay current.
    # _card_to_dict returns ISO strings; the cache holds datetimes — parse back.
    if card_dict.get("card_type") == "kanji":
        def _to_dt(v):
            if v is None or isinstance(v, datetime):
                return v
            return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        _KCARDS[card_dict["item_key"]] = {
            "state": updated["state"],
            "due_at": _to_dt(updated["due_at"]),
            "last_review": _to_dt(updated.get("last_review")),
            "scheduled_days": updated["scheduled_days"],
            "reps": updated["reps"],
            "lapses": updated["lapses"],
        }

    # Serialise datetime for JSON
    ps = {k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in previous_state.items()}
    return {"due_at": updated["due_at"], "state": updated["state"], "scheduled_days": updated["scheduled_days"], "previous_state": ps}


@app.post("/api/review/undo")
def undo_card(body: dict):
    """Revert the last rating by restoring pre-rating FSRS state."""
    card_id = body.get("card_id")
    ps = body.get("previous_state", {})
    if not card_id or not ps:
        raise HTTPException(status_code=400, detail="card_id and previous_state required")
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE cards SET
                due_at = %s, stability = %s, difficulty = %s,
                elapsed_days = %s, scheduled_days = %s,
                reps = %s, lapses = %s, state = %s,
                last_review = %s, step = %s
            WHERE id = %s
        """, (
            ps.get("due_at"), ps.get("stability"), ps.get("difficulty"),
            ps.get("elapsed_days"), ps.get("scheduled_days"),
            ps.get("reps"), ps.get("lapses"), ps.get("state"),
            ps.get("last_review"), ps.get("step"),
            card_id,
        ))
        # Remove the review_log entry for this card's last review
        cur.execute("DELETE FROM review_log WHERE id = (SELECT id FROM review_log WHERE card_id=%s ORDER BY id DESC LIMIT 1)", (card_id,))
    conn.commit()
    release_conn(conn)
    return {"ok": True}


@app.post("/api/review/bury")
def bury_card(body: dict):
    """Push card's due date to tomorrow without affecting SRS state.

    A card can only be buried once in a row. The bury date is stamped into
    card_data.buried_on and cleared the next time the card is actually rated,
    so a card can't be pushed forward day after day and never reviewed.
    """
    card_id = body.get("card_id")
    if not card_id:
        raise HTTPException(status_code=400, detail="card_id required")
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT card_data FROM cards WHERE id = %s", (card_id,))
        row = cur.fetchone()
    if not row:
        release_conn(conn)
        raise HTTPException(status_code=404, detail="Card not found")
    buried_on = (row["card_data"] or {}).get("buried_on")
    if buried_on:
        release_conn(conn)
        raise HTTPException(
            status_code=409,
            detail=f"Already buried on {buried_on} — review it before burying again.",
        )
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE cards
                  SET due_at = NOW() + INTERVAL '1 day',
                      card_data = COALESCE(card_data, '{}'::jsonb)
                                  || jsonb_build_object('buried_on', %s::text)
                WHERE id = %s""",
            (datetime.now(timezone.utc).date().isoformat(), card_id),
        )
    conn.commit()
    release_conn(conn)
    return {"ok": True}


# ── Kanji browser ──────────────────────────────────────────────────────────────

@app.get("/api/kanji/browse")
def kanji_browse(page: int = 1, per_page: int = 200, unlocked_only: bool = False):
    """Pure in-memory — no DB round-trip."""
    source = [kd for kd in _KD if kd["rtk_index"] in _KK] if unlocked_only else _KD
    total = len(source)
    held = _held_keys("kanji")
    offset = (page - 1) * per_page
    page_items = source[offset: offset + per_page]

    items = []
    for kd in page_items:
        kk = _KK.get(kd["rtk_index"])
        char = kk["character"] if kk else kd["character"]
        card = _KCARDS.get(char)
        # Compute interval from due - last_review (more reliable than stored value)
        interval_days = None
        if card:
            due = card.get("due_at")
            lr = card.get("last_review")
            if isinstance(due, datetime) and isinstance(lr, datetime):
                interval_days = max(0, (due - lr).days)
            else:
                interval_days = card.get("scheduled_days")
        items.append({
            "rtk_index":    kd["rtk_index"],
            "character":    char,
            "keyword":      kk["keyword"]   if kk else kd["keyword"],
            "story":        kk["story"]     if kk else kd["story"],
            "rtk_story":    kd["story"],
            "primitive_desc": kd["primitive_desc"],
            "primitive_intro": _PI.get(kd["rtk_index"]),
            "unlocked":     kk is not None,
            "date_unlocked": kk["date_unlocked"].isoformat() if kk and kk.get("date_unlocked") else None,
            "user_primitives": kk["user_primitives"] if kk else [],
            "card_state":   card["state"] if card else None,
            "due_at":       card["due_at"].isoformat() if card and card.get("due_at") else None,
            "scheduled_days": interval_days,
            "reps":         card["reps"] if card else 0,
            "lapses":       card["lapses"] if card else 0,
            "held":         char in held,
        })
    return {"total": total, "page": page, "per_page": per_page, "items": items}


def _held_keys(card_type: str) -> set:
    """item_keys still waiting in the recovery backlog — shown as 'queued', not
    'N days overdue', since their due date no longer says when they come up."""
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("""SELECT c.item_key FROM recovery_backlog rb JOIN cards c ON c.id = rb.card_id
                           WHERE rb.released_on IS NULL AND c.card_type = %s""", (card_type,))
            return {r[0] for r in cur.fetchall()}
    return _query(_run)


@app.get("/api/kanji/{character}/data")
def kanji_detail(character: str):
    # Find in cache by character
    kk_entry = next((kk for kk in _KK.values() if kk["character"] == character), None)
    kd_entry = next((kd for kd in _KD if kd["character"] == character), None)
    if not kd_entry and not kk_entry:
        raise HTTPException(status_code=404, detail="Not found")

    kd = kd_entry or {}
    kk = kk_entry or {}
    rtk_index = kd.get("rtk_index") or kk.get("rtk_index")

    # Card state is the only thing that needs a DB query (changes on review)
    card = {}
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT id, state, due_at, reps, lapses, stability, scheduled_days FROM cards WHERE card_type='kanji' AND item_key=%s",
            (character,)
        )
        row = cur.fetchone()
        if row:
            card = dict(row)
            cur.execute("SELECT released_on IS NULL AS held FROM recovery_backlog WHERE card_id = %s",
                        (card["id"],))
            rb = cur.fetchone()
            card["held"] = bool(rb and rb["held"])
        cur.execute(f"""SELECT COUNT(*) AS n FROM kanji_lookups WHERE character = %s
                        AND cleared_at IS NULL AND day > CURRENT_DATE - {LOOKUP_WINDOW_DAYS}""",
                    (character,))
        lookups = cur.fetchone()["n"]
    release_conn(conn)

    return {
        "character":    kk.get("character") or kd.get("character"),
        "rtk_index":    rtk_index,
        "rtk_keyword":  kd.get("keyword"),
        "rtk_story":    kd.get("story"),
        "primitive_desc": kd.get("primitive_desc"),
        "alternative_kanji": kd.get("alternative_kanji"),
        "stroke_count": kd.get("stroke_count"),
        "keyword":      kk.get("keyword"),
        "story":        kk.get("story"),
        "date_unlocked": kk.get("date_unlocked"),
        "user_primitives": kk.get("user_primitives") or [],
        "card_id":      card.get("id"),
        "card_state":   card.get("state"),
        "due_at":       card.get("due_at"),
        "scheduled_days": card.get("scheduled_days"),
        "reps":         card.get("reps"),
        "lapses":       card.get("lapses"),
        "stability":    card.get("stability"),
        "held":         card.get("held", False),
        "lookups":      lookups,
    }


# ── Kanji looked up while reading ─────────────────────────
# Tapping a kanji tag in a passage means it wasn't recognised in context. The kanji
# card (keyword → kanji) trains production; this is the recognition side, and only
# for the kanji that actually trip up reading. One lookup per kanji per passage per
# day. Effects: a held kanji jumps the recovery queue (_release), and the kanji
# shows up in the "Looked up while reading" quiz (KanjiCard.quiz) until marked
# known there. Nothing here touches SRS scheduling.

class KanjiLookup(BaseModel):
    character: str
    passage_id: str = ""
    word: str | None = None


@app.post("/api/kanji/lookup")
def kanji_lookup(body: KanjiLookup):
    if len(body.character) != 1:
        raise HTTPException(status_code=400, detail="one kanji")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO kanji_lookups (character, passage_id, word, day)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (character, passage_id, day)
                DO UPDATE SET cleared_at = NULL, word = COALESCE(EXCLUDED.word, kanji_lookups.word)
            """, (body.character, body.passage_id or "", body.word, _logical_today()))
        conn.commit()
    finally:
        release_conn(conn)
    return {"ok": True}


@app.get("/api/kanji/lookups")
def kanji_lookups():
    """Kanji looked up in the last LOOKUP_WINDOW_DAYS and not since marked known,
    most-looked-up first, with the words they were met in."""
    def _run(conn):
        cur = conn.cursor()
        cur.execute(f"""
            SELECT kl.character, COUNT(*) AS times, MAX(kl.looked_at) AS last,
                   ARRAY_REMOVE(ARRAY_AGG(DISTINCT kl.word), NULL) AS words,
                   COALESCE(kk.keyword, kd.keyword) AS keyword, kd.rtk_index
            FROM kanji_lookups kl
            LEFT JOIN known_kanji kk ON kk.character = kl.character
            LEFT JOIN kanji_data kd ON kd.character = kl.character
            WHERE kl.cleared_at IS NULL AND kl.day > CURRENT_DATE - {LOOKUP_WINDOW_DAYS}
            GROUP BY kl.character, kk.keyword, kd.keyword, kd.rtk_index
            ORDER BY times DESC, last DESC
        """)
        return [{"character": c, "times": t, "last": l.isoformat() if l else None,
                 "words": w[:4], "keyword": k, "rtk_index": i}
                for c, t, l, w, k, i in cur.fetchall()]
    return {"items": _query(_run)}


class KanjiLookupClear(BaseModel):
    character: str


@app.post("/api/kanji/lookups/clear")
def kanji_lookups_clear(body: KanjiLookupClear):
    """'Knew it' in the quiz — drop the kanji from the list until it's looked up again."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE kanji_lookups SET cleared_at = NOW() WHERE character = %s AND cleared_at IS NULL",
                        (body.character,))
        conn.commit()
    finally:
        release_conn(conn)
    return {"ok": True}


class UnlockRequest(BaseModel):
    character: str


@app.post("/api/kanji/unlock")
def unlock_kanji(body: UnlockRequest):
    """Mark a kanji as known and create its FSRS card."""
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        # Get rtk_index from kanji_data
        cur.execute("""
            SELECT kd.rtk_index, kd.keyword
            FROM kanji_data kd
            WHERE kd.character = %s
        """, (body.character,))
        kd_row = cur.fetchone()
        if not kd_row:
            release_conn(conn)
            raise HTTPException(status_code=404, detail="Kanji not in RTK data")

        now = datetime.now(timezone.utc)
        # Upsert into known_kanji
        cur.execute("""
            INSERT INTO known_kanji (character, rtk_index, keyword, date_unlocked)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (character) DO NOTHING
        """, (body.character, kd_row["rtk_index"], kd_row["keyword"], now))

        # Create FSRS card
        card = new_card()
        cur.execute("""
            INSERT INTO cards (card_type, item_key, due_at, stability, difficulty,
                elapsed_days, scheduled_days, reps, lapses, state, last_review, step)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (card_type, item_key) DO NOTHING
            RETURNING id
        """, (
            "kanji", body.character,
            card["due_at"], card["stability"], card["difficulty"],
            card["elapsed_days"], card["scheduled_days"],
            card["reps"], card["lapses"], card["state"],
            card["last_review"], card.get("step"),
        ))
    conn.commit()
    release_conn(conn)
    rtk_index = kd_row["rtk_index"]
    if rtk_index not in _KK:
        _KK[rtk_index] = {
            "rtk_index": rtk_index,
            "character": body.character,
            "keyword": kd_row["keyword"],
            "story": None,
            "date_unlocked": now,
            "user_primitives": [],
        }
    def _to_dt(v):
        if v is None or isinstance(v, datetime):
            return v
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    _KCARDS[body.character] = {
        "state": card["state"],
        "due_at": _to_dt(card["due_at"]),
        "last_review": _to_dt(card.get("last_review")),
        "scheduled_days": card["scheduled_days"],
        "reps": card["reps"],
        "lapses": card["lapses"],
    }
    # Kana cards whose kanji spelling this unlock completes become kanji cards now.
    conn = get_conn()
    with conn.cursor() as cur:
        upgraded = _upgrade_kana_cards(cur)
    conn.commit()
    release_conn(conn)

    # Vocab waiting on this kanji is now unsuspended (the rule is derived, so there
    # is nothing to update) — report how many woke up so the UI can say so.
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FROM cards c
            WHERE c.card_type = 'vocab'
              AND c.item_key LIKE %s
              AND c.card_data->>'suspend_mode' IS NULL   -- 'never' cards were never asleep
              AND """ + ACTIVE_SQL,
            ('%' + body.character + '%',))
        woke = cur.fetchone()[0]
    release_conn(conn)
    return {"ok": True, "character": body.character, "unsuspended": woke,
            "upgraded": [{"kana": k, "kanji": f} for k, f in upgraded]}


@app.post("/api/grammar-chat")
async def grammar_chat(body: dict):
    import anthropic
    client = anthropic.Anthropic()

    sentence  = body.get("sentence", "")
    breakdown = body.get("breakdown", "")
    messages  = body.get("messages", [])

    system = f"""You are a Japanese grammar expert helping a student understand a specific sentence.

Source sentence: 「{sentence}」

Structural breakdown already shown to the student:
---
{breakdown}
---

Answer follow-up questions about this sentence. Be concise and specific to these exact words.
Use Cure Dolly framing where relevant (が = true subject, は = topic outside the logical engine,
ている = ongoing vs resultant, etc.). Reference the actual Japanese words when explaining."""

    # Open the stream BEFORE responding, so an API failure (no credits, overload) comes
    # back as an error status the chat can show — once a 200 has started streaming, a
    # failure just ends the body and the chat silently showed an empty answer.
    mgr = client.messages.stream(
        model="claude-sonnet-4-6",
        max_tokens=1024,
        system=system,
        messages=messages,
    )
    try:
        s = mgr.__enter__()
    except anthropic.APIError as e:
        msg = ("Out of Anthropic API credits — top up under Plans & Billing at console.anthropic.com."
               if "credit balance" in str(e) else f"The model call failed: {getattr(e, 'message', e)}")
        return JSONResponse({"detail": msg}, status_code=503)

    def stream():
        try:
            for text in s.text_stream:
                yield text
        finally:
            mgr.__exit__(None, None, None)

    return StreamingResponse(stream(), media_type="text/plain")


# Per-word TTS — generates and caches an MP3 for any word/phrase. Cached forever by
# hash of the input. Lets the frontend play reliable Google TTS audio for any word,
# replacing the unreliable browser Web Speech API.
@app.get("/api/tts/word")
def tts_word(text: str):
    import hashlib
    from lib.tts import _synthesize, VOICE_SHAYA
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text required")
    if len(text) > 80:
        raise HTTPException(status_code=400, detail="text too long")
    h = hashlib.md5(text.encode("utf-8")).hexdigest()
    rel_path = f"audio/words/{h}.mp3"
    fs_path = Path("static") / rel_path
    if not fs_path.exists():
        fs_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fs_path.write_bytes(_synthesize(text, voice=VOICE_SHAYA, speaking_rate=0.9))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"TTS failed: {e}")
    return RedirectResponse(f"/{rel_path}", status_code=302)


# ── AnkiConnect-compatible mining endpoint ────────────────
# Yomitan (popup dictionary) and asbplayer (subtitles on YouTube/any video) mine words
# into Anki through AnkiConnect. POST /ankiconnect speaks enough of that protocol that
# they mine straight into Yomie instead: one deck "Yomie", one model "Yomie". A note IS
# a vocab card (note id = card id). Auth is a key derived from SESSION_SECRET
# (`_anki_key()`), not the cookie — extensions can't send it. Media goes to
# static/audio/mined/ (the persistent audio volume).
# ── Shows (lib/media) ──────────────────────────────────────────────────────────
# A show's episodes, read like passages: every subtitle line annotated, with a
# timestamp, speaker, translation and per-scene summary. Imported from subtitle files
# (scripts/import_subs.py), prepared on demand (~10 min, runs in the background).

def _media_context(conn, ep_id: int, i: int) -> dict:
    """What a card saved from an episode line carries: the line with furigana, its
    translation, the cached breakdown, and "Yuru Camp 1 · 3:41" as its source."""
    from lib import media
    ep = media.load(conn, ep_id)
    if not ep or not (0 <= i < len(ep["lines"])):
        return {}
    ln = ep["lines"][i]
    return {
        "media_episode": ep_id, "media_line": i, "passage_id": "", "sentence_idx": -1,
        "sentence_plain": ln["text"], "sentence_html": media.line_html(ep, i),
        "sentence_translation": media.clean_en(ln.get("en", "")),
        "sentence_breakdown": (ep.get("breakdowns") or {}).get(str(i), ""),
        "source_title": media.source_title(ep, i),
    }


@app.get("/api/media")
def media_list():
    def q(conn):
        with conn.cursor() as cur:
            cur.execute("""SELECT id, show, number, title, summary, status, progress, error,
                                  jsonb_array_length(lines), prepared_at
                           FROM media_episodes ORDER BY show, number""")
            eps = cur.fetchall()
            cur.execute("""SELECT (m->>'media_episode')::int, COUNT(*) FROM cards,
                                  jsonb_array_elements(card_data->'meanings') m
                           WHERE card_type='vocab' AND m ? 'media_episode' GROUP BY 1""")
            saved = dict(cur.fetchall())
        return eps, saved
    eps, saved = _query(q)
    from lib import media
    return {"running": media.SHOW_STATE["running"], "running_episode": media.SHOW_STATE["episode"],
            "stage": media.SHOW_STATE["stage"],
            "episodes": [{"id": r[0], "show": r[1], "number": r[2], "title": r[3], "summary": r[4],
                          "status": r[5], "progress": {k: v for k, v in (r[6] or {}).items() if k != "chunks"},
                          "error": r[7], "lines": r[8], "saved": saved.get(r[0], 0)} for r in eps]}


@app.get("/api/media/{ep_id}")
def media_episode(ep_id: int):
    from lib import media
    ep = _query(lambda conn: media.load(conn, ep_id))
    if not ep:
        raise HTTPException(status_code=404, detail="Not found")
    ep["series_episodes"] = (ep.pop("progress", None) or {}).get("series_episodes")
    ep.pop("hints", None)
    return ep


@app.get("/api/media/{ep_id}/saved")
def media_saved(ep_id: int):
    """Lines you've saved words from → whether they have the anime clip yet (asbplayer ⇧⌃U)."""
    def q(conn):
        with conn.cursor() as cur:
            cur.execute("""SELECT (m->>'media_line')::int, BOOL_OR(COALESCE(m->>'sentence_audio_url', '') <> '')
                           FROM cards, jsonb_array_elements(card_data->'meanings') m
                           WHERE card_type='vocab' AND (m->>'media_episode')::int = %s GROUP BY 1""", (ep_id,))
            return {str(line): clip for line, clip in cur.fetchall()}
    return _query(q)


@app.get("/api/media/{ep_id}/collected")
def media_collected(ep_id: int):
    """{token base: card id} for words in the episode that are in the deck under their
    other spelling (もの here, 物 on the card) — the same rule as _same_word_card, so the
    green underline and the word card's "Already collected" agree."""
    def q(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT tokens FROM media_episodes WHERE id = %s", (ep_id,))
            row = cur.fetchone()
            cur.execute("SELECT id, item_key, card_data FROM cards WHERE card_type = 'vocab'")
            cards = cur.fetchall()
        keys = {k for _, k, _ in cards}
        by_reading = {}
        for cid, key, cd in cards:
            cd = cd or {}
            by_reading.setdefault(_card_reading(key, cd), []).append(
                (cid, key, set().union(*[_def_words(d) for d in _card_defs(cd)] or [set()])))
        out = {}
        for t in (row and row[0]) or []:
            base = t.get("base") or t.get("surface") or ""
            reading = t.get("base_reading") or t.get("reading") or ""
            if not base or base in keys or base in out or t.get("pos") in ("particle", "auxiliary", "other"):
                continue
            mine = _def_words(t.get("base_definition") or "") | _def_words(t.get("definition") or "")
            for cid, key, theirs in by_reading.get(reading, []):
                # one spelling must be the bare kana reading (see _same_word_card)
                if (base == reading or key == reading) and mine & theirs:
                    out[base] = cid
                    break
        return out
    return _query(q)


@app.post("/api/media/{ep_id}/prepare")
def media_prepare(ep_id: int):
    from lib import media
    if _GEN_STATE.get("running"):
        raise HTTPException(status_code=409, detail="A passage is generating — try again when it's done")
    if not media.start_prepare(ep_id):
        raise HTTPException(status_code=409, detail="Another episode is being prepared")
    return {"ok": True}


@app.post("/api/media/{ep_id}/breakdown")
def media_breakdown(ep_id: int, body: dict = Body(...)):
    from lib import media
    i = int(body.get("line", -1))
    conn = get_conn()
    try:
        return {"breakdown": media.ensure_breakdown(conn, ep_id, i)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        release_conn(conn)


ANKI_MODEL_FIELDS = ["Word", "Reading", "Meaning", "Sentence", "SentenceAudio",
                     "Picture", "WordAudio", "Source"]
_MINED_DIR = Path("static/audio/mined")


def _anki_key() -> str:
    import hmac, hashlib
    secret = os.environ.get("SESSION_SECRET", "dev")
    return hmac.new(secret.encode(), b"ankiconnect", hashlib.sha256).hexdigest()[:24]


def _strip_html(s: str) -> str:
    import html as _html
    s = re.sub(r"<br\s*/?>|</li>|</div>|</p>", "; ", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    s = re.sub(r"(\s*;\s*)+", "; ", s)
    return re.sub(r"\s+", " ", s).strip(" ;")


def _gloss_text(raw: str, limit: int = 6) -> str:
    """Yomitan's {glossary-brief} is a whole structured dictionary entry: POS tags,
    notes, example sentences with furigana. Keep only the glosses ("to make; to
    produce; …"). Structured-content dictionaries mark them data-sc-content="glossary";
    anything else falls back to plain text minus ruby readings and tags."""
    from html.parser import HTMLParser
    SKIP = ("example", "xref", "note", "forms", "attribution", "extra", "info", "antonym",
            "sense-note", "lang-source", "tag", "frequency")

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.stack, self.glosses, self.plain, self.found = [], [], [], False

        def handle_starttag(self, tag, attrs):
            if tag in ("br", "img"):
                return
            a = dict(attrs)
            sc = (a.get("data-sc-content") or "") + " " + (a.get("class") or "") + " " + (a.get("data-category") or "")
            skip = tag in ("rt", "rp") or any(s in sc for s in SKIP)
            gloss = "glossary" in (a.get("data-sc-content") or "")
            parent = self.stack[-1] if self.stack else {"skip": False, "gloss": False}
            node = {"tag": tag, "skip": parent["skip"] or skip, "gloss": parent["gloss"] or gloss}
            if gloss:
                self.found = True
            if node["gloss"] and tag == "li" and not node["skip"]:
                self.glosses.append("")
            self.stack.append(node)

        def handle_endtag(self, tag):
            while self.stack:
                if self.stack.pop()["tag"] == tag:
                    break

        def handle_data(self, data):
            node = self.stack[-1] if self.stack else {"skip": False, "gloss": False}
            if node["skip"]:
                return
            if node["gloss"]:
                if not self.glosses:
                    self.glosses.append("")
                self.glosses[-1] += data
            self.plain.append(data)

    p = P()
    try:
        p.feed(raw or "")
    except Exception:
        return _strip_html(raw)[:400]
    glosses = [re.sub(r"\s+", " ", g).strip(" ;") for g in p.glosses]
    glosses = [g for g in glosses if g and not re.search(r"[ぁ-んァ-ン一-鿿]", g)]
    if glosses:
        return "; ".join(dict.fromkeys(glosses[:limit]))[:400]
    text = re.sub(r"\s+", " ", " ".join(p.plain)).strip()
    return text[:400]


def _media_url(value: str, kind: str) -> str:
    """'[sound:x.mp3]' / '<img src="x.jpg">' → '/audio/mined/x'."""
    pat = r"\[sound:([^\]]+)\]" if kind == "sound" else r"<img[^>]*src=[\"']?([^\"' >]+)"
    m = re.search(pat, value or "")
    return f"/audio/mined/{m.group(1)}" if m else ""


def _store_media(filename: str, data: str = None, url: str = None) -> str:
    import base64, urllib.request
    name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(filename or ""))[:120]
    if not name or name.startswith("."):
        raise ValueError("bad filename")
    if data:
        raw = base64.b64decode(data)
    elif url and url.startswith(("http://", "https://")):
        with urllib.request.urlopen(url, timeout=10) as r:
            raw = r.read(15_000_001)
    else:
        raise ValueError("storeMediaFile needs data or an http(s) url")
    if len(raw) > 15_000_000:
        raise ValueError("file too large")
    _MINED_DIR.mkdir(parents=True, exist_ok=True)
    (_MINED_DIR / name).write_bytes(raw)
    return name


def _note_media(note: dict) -> dict:
    """AnkiConnect lets a note carry audio/picture/video lists ({data|url, filename,
    fields}); store each and return {field: '[sound:..]' | '<img ..>'}."""
    out = {}
    for kind in ("audio", "picture", "video"):
        for item in note.get(kind) or []:
            try:
                name = _store_media(item.get("filename"), item.get("data"), item.get("url"))
            except Exception:
                continue
            tag = f'<img src="{name}">' if kind == "picture" else f"[sound:{name}]"
            for f in item.get("fields") or []:
                out[f] = (out.get(f, "") + tag)
    return out


def _parse_source(raw: str):
    """Source field → (url, title). Yomitan sends '{document-title} <a href="url">url</a>'
    (HTML-escaped: &#x3D;); asbplayer sends 'title (0:01:23)' and/or the page URL. A
    timestamp becomes YouTube's t= so "→ video" opens at the line."""
    import html as _html
    raw = _html.unescape(raw or "")
    href = re.search(r'href="([^"]+)"', raw)
    bare = re.search(r"https?://[^\s<\"]+", raw)
    url = href.group(1) if href else (bare.group(0) if bare else "")
    text = _strip_html(re.sub(r"<a[^>]*>.*?</a>", " ", raw))
    text = re.sub(r"https?://\S+", " ", text).strip(" ;")
    ts = re.search(r"\((?:(\d+):)?(\d{1,2}):(\d{2})(?:\.\d+)?\)\s*$", text)
    if ts:
        secs = int(ts.group(1) or 0) * 3600 + int(ts.group(2)) * 60 + int(ts.group(3))
        text = text[:ts.start()]
        if url and re.search(r"youtube\.com/watch|youtu\.be/", url):
            url = re.sub(r"[?&]t=\d+s?", "", url)
            url += ("&" if "?" in url else "?") + f"t={secs}s"
    title = re.sub(r"\s*-\s*YouTube\s*$", "", re.sub(r"\s+", " ", text)).strip(" ;-")
    return url, title


def _mined_meaning(fields: dict) -> dict:
    """Fields of a mined note → the meaning-dict shape every vocab card uses."""
    src_url, src_title = _parse_source(fields.get("Source", ""))
    sentence = _strip_html(fields.get("Sentence", ""))
    return {
        "definition": _gloss_text(fields.get("Meaning", "")),
        "meaning_raw": (fields.get("Meaning") or "")[:20000],   # what Yomitan sent, for re-parsing
        "sentence_plain": sentence,
        "sentence_html": html_escape(sentence),
        "sentence_audio_url": _media_url(fields.get("SentenceAudio", ""), "sound"),
        "image_url": _media_url(fields.get("Picture", ""), "img"),
        "source_url": src_url,
        "source_title": src_title,
    }


def html_escape(s: str) -> str:
    import html as _html
    return _html.escape(s or "", quote=False)


def _anki_add_note(cur, note: dict):
    """addNote → a new vocab card. Returns the card id, or raises ValueError."""
    from datetime import datetime as _dt, timezone as _tz
    fields = {**(note.get("fields") or {}), **_note_media(note)}
    word = _strip_html(fields.get("Word", ""))
    if not word:
        raise ValueError("Word field is empty")
    reading = _strip_html(fields.get("Reading", "")) or word
    existing = _anki_find_word(cur, word, reading, fields)
    if existing:
        # Already in the deck (from a passage, or another line): mining it from an
        # episode line adds that line to the card — then ⇧⌃U gives it the clip.
        added = _anki_add_sighting(cur, existing, fields, word)
        if added:
            return existing
        raise ValueError("cannot create note because it is a duplicate")
    m = _mined_meaning(fields)
    pitch_accent, pitch_source = _card_pitch(word, reading)
    meaning = {**m, "base_definition": m["definition"], "reading": reading, "base_reading": reading,
               "pitch_accent": pitch_accent, "pitch_source": pitch_source,
               "passage_id": "", "sentence_idx": -1, "added_at": _dt.now(_tz.utc).isoformat()}
    # Mined from an episode Yomie has prepared? Then the card gets that line's
    # furigana, translation and breakdown, and "Yuru Camp 1 · 3:41" as its source.
    from lib import media
    hit = media.find_line(cur, m["sentence_plain"], word)
    if hit:
        ctx = _media_context(cur.connection, *hit)
        meaning.update(ctx)
        m.update({k: ctx[k] for k in ("sentence_plain", "sentence_html")})
    card_data = {
        "surface": word, "base": word, "reading": reading, "base_reading": reading,
        "definition": m["definition"], "base_definition": m["definition"], "pos": "",
        "pitch_accent": pitch_accent, "pitch_source": pitch_source,
        "sentence_plain": m["sentence_plain"], "sentence_html": m["sentence_html"],
        "sentence_audio_url": m["sentence_audio_url"], "image_url": m["image_url"],
        "source_url": m["source_url"], "source_title": m["source_title"],
        "kanji_entries": _kanji_info(word), "passage_id": "", "sentence_idx": -1,
        "mined": True, "meanings": [meaning],
    }
    card = new_card()
    cur.execute("""
        INSERT INTO cards (card_type, item_key, due_at, stability, difficulty,
            elapsed_days, scheduled_days, reps, lapses, state, last_review, step, card_data)
        VALUES ('vocab', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (card_type, item_key) DO NOTHING RETURNING id
    """, (word, card["due_at"], card["stability"], card["difficulty"], card["elapsed_days"],
          card["scheduled_days"], card["reps"], card["lapses"], card["state"],
          card["last_review"], card.get("step"), json.dumps(card_data, ensure_ascii=False)))
    row = cur.fetchone()
    if not row:
        raise ValueError("cannot create note because it is a duplicate")
    if hit:
        card_data.update({k: v for k, v in meaning.items() if k.startswith(("media_", "sentence_", "source_"))})
        cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s",
                    (json.dumps(card_data, ensure_ascii=False), row[0]))
        media.fill_card_breakdown(row[0], *hit)
    if not _CJK.search(word):
        _check_new_card_async(word)
    return row[0]


def _sighting_line(cur, card_id, fields, word):
    """The prepared episode line this mined sentence is, if the card doesn't have it yet."""
    from lib import media
    hit = media.find_line(cur, _strip_html(fields.get("Sentence", "")), word)
    if not hit:
        return None
    cur.execute("""SELECT 1 FROM cards WHERE id=%s AND card_data->'meanings' @> jsonb_build_array(
                       jsonb_build_object('media_episode', %s::int, 'media_line', %s::int))""", (card_id, *hit))
    return None if cur.fetchone() else hit


def _anki_add_sighting(cur, card_id, fields, word) -> bool:
    from datetime import datetime as _dt, timezone as _tz
    from lib import media
    hit = _sighting_line(cur, card_id, fields, word)
    if not hit:
        return False
    cur.execute("SELECT card_data FROM cards WHERE id=%s", (card_id,))
    cd = cur.fetchone()[0] or {}
    meanings = cd.get("meanings") or []
    first = meanings[0] if meanings else cd
    # The same word met again — shown on review as "Also seen in", not a new meaning.
    meanings.append({**_media_context(cur.connection, *hit), "same_sense": True,
                     "definition": first.get("definition", ""), "base_definition": first.get("base_definition", ""),
                     "reading": first.get("reading", ""), "base_reading": first.get("base_reading", ""),
                     "pitch_accent": first.get("pitch_accent"), "added_at": _dt.now(_tz.utc).isoformat()})
    cd["meanings"] = meanings
    cd["mined"] = True
    cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s", (json.dumps(cd, ensure_ascii=False), card_id))
    media.fill_card_breakdown(card_id, *hit)
    return True


def _anki_find_word(cur, word, reading, fields):
    """The card this word already is — same key, or the same word in another spelling."""
    cur.execute("SELECT id FROM cards WHERE card_type='vocab' AND item_key=%s", (word,))
    row = cur.fetchone()
    if row:
        return row[0]
    dup = _same_word_card(cur, word, reading, [_strip_html(fields.get("Meaning", ""))])
    return dup and dup.get("id")


def _anki_note_info(cur, ids):
    cur.execute("SELECT id, item_key, card_data FROM cards WHERE card_type='vocab' AND id = ANY(%s)",
                (list(ids),))
    out = []
    for cid, key, cd in cur.fetchall():
        cd = cd or {}
        m = (cd.get("meanings") or [cd])[0]
        def media(u, kind):
            n = (u or "").rsplit("/", 1)[-1]
            return (f"[sound:{n}]" if kind == "sound" else f'<img src="{n}">') if n else ""
        vals = {"Word": key, "Reading": cd.get("base_reading") or cd.get("reading") or "",
                "Meaning": m.get("definition") or cd.get("definition") or "",
                "Sentence": m.get("sentence_plain") or "",
                "SentenceAudio": media(m.get("sentence_audio_url"), "sound"),
                "Picture": media(m.get("image_url"), "img"), "WordAudio": "",
                "Source": " ".join(x for x in (m.get("source_title"), m.get("source_url")) if x)}
        out.append({"noteId": cid, "modelName": "Yomie", "tags": ["yomie"], "cards": [cid],
                     "fields": {f: {"value": vals[f], "order": i} for i, f in enumerate(ANKI_MODEL_FIELDS)}})
    return out


def _anki_update(cur, note: dict):
    """updateNoteFields — asbplayer's "update last card" adds the clip + screenshot.

    asbplayer always picks the NEWEST card. When the subtitle it sends is a line of a
    prepared episode, the clip goes instead to every card saved from that line — so
    words saved while reading in Yomie get their clip whenever their line plays, in
    any order, not only right after being added."""
    fields = {**(note.get("fields") or {}), **_note_media(note)}
    sentence = _strip_html(fields.get("Sentence", ""))
    if sentence:
        from lib import media
        hit = media.find_line(cur, sentence)
        if hit:
            cur.execute("""SELECT id FROM cards WHERE card_type='vocab'
                             AND card_data->'meanings' @> jsonb_build_array(
                                 jsonb_build_object('media_episode', %s::int, 'media_line', %s::int))""", hit)
            ids = [r[0] for r in cur.fetchall()]
            if not ids:
                # Falling back to the newest card would put this clip on some other word.
                raise ValueError("No card is saved from this line yet — add the word with Yomitan's + first")
            for i in ids:
                _anki_apply(cur, i, dict(fields), hit)
            return
    _anki_apply(cur, note.get("id"), fields)


def _anki_apply(cur, cid, fields: dict, line=None):
    cur.execute("SELECT card_data FROM cards WHERE card_type='vocab' AND id=%s", (cid,))
    row = cur.fetchone()
    if not row:
        raise ValueError(f"note {cid} not found")
    cd = row[0] or {}
    # asbplayer's Source is "title (0:03:41)" without a URL — borrow the card's own
    # video URL so the timestamp still lands on it.
    import html as _html
    if fields.get("Source") and not re.search(r"https?://", _html.unescape(fields["Source"])) and cd.get("source_url"):
        fields["Source"] += " " + cd["source_url"]
    m = _mined_meaning(fields)
    patch = {}
    if "Sentence" in fields and m["sentence_plain"]:
        patch.update(sentence_plain=m["sentence_plain"], sentence_html=m["sentence_html"])
    if m["sentence_audio_url"]:
        patch["sentence_audio_url"] = m["sentence_audio_url"]
    if m["image_url"]:
        patch["image_url"] = m["image_url"]
    if "Meaning" in fields and m["definition"]:
        patch.update(definition=m["definition"], base_definition=m["definition"])
    if m["source_url"] or m["source_title"]:
        patch.update(source_url=m["source_url"] or cd.get("source_url", ""),
                     source_title=m["source_title"] or cd.get("source_title", ""))
    meanings = cd.get("meanings") or []
    # Patch the meaning saved from this episode line; else the newest mined meaning
    # (the one this clip belongs to), else the first.
    target = None
    if line:
        target = next((x for x in meanings if (x.get("media_episode"), x.get("media_line")) == tuple(line)), None)
    if target is None:
        target = next((x for x in reversed(meanings) if not x.get("passage_id")), meanings[0] if meanings else None)
    if target is not None and target.get("media_episode") is None and m["sentence_plain"]:
        from lib import media
        hit = media.find_line(cur, m["sentence_plain"], cd.get("surface", ""))
        if hit:
            target.update(_media_context(cur.connection, *hit))
            media.fill_card_breakdown(cid, *hit)
    if target is not None and target.get("media_episode") is not None:
        # The episode line already has the furigana sentence and a better source
        # label than the page title — keep those, take only the clip and still.
        for k in ("sentence_plain", "sentence_html", "source_title"):
            patch.pop(k, None)
        patch["source_title"] = target.get("source_title", "")
        cd.update({k: target[k] for k in ("sentence_plain", "sentence_html", "sentence_translation",
                                          "media_episode", "media_line") if k in target})
    if target is not None:
        target.update(patch)
    cd.update(patch)
    cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s", (json.dumps(cd, ensure_ascii=False), cid))


def _anki_find(cur, query: str):
    q = query or ""
    added = re.search(r"added:(\d+)", q)
    if added:
        cur.execute("""SELECT id FROM cards WHERE card_type='vocab' AND card_data->>'mined' = 'true'
                         AND (card_data->'meanings'->0->>'added_at')::timestamptz > NOW() - %s * INTERVAL '1 day'
                       ORDER BY id""", (int(added.group(1)),))
        return [r[0] for r in cur.fetchall()]
    # Yomitan checks duplicates with '"word:食べる"', several OR-ed together, and may
    # narrow a batch with 'nid:1,2,3 (...)'.
    words = re.findall(r'(?i)"?(?:word|expression):([^"\s)]+)"?', q)
    nid = re.search(r"nid:([\d,]+)", q)
    nids = [int(x) for x in nid.group(1).split(",") if x] if nid else None
    if words:
        cur.execute("SELECT id FROM cards WHERE card_type='vocab' AND item_key = ANY(%s) ORDER BY id", (words,))
        ids = [r[0] for r in cur.fetchall()]
        return [i for i in ids if nids is None or i in nids]
    return nids or []


def _anki_action(cur, action: str, p: dict, ver: int = 6):
    if action == "version":
        return 6
    if action == "requestPermission":
        return {"permission": "granted", "requireApiKey": True, "version": 6}
    if action in ("deckNames", "modelNames"):
        return ["Yomie"]
    if action in ("deckNamesAndIds", "modelNamesAndIds"):
        return {"Yomie": 1}
    if action == "modelFieldNames":
        return ANKI_MODEL_FIELDS
    if action == "getTags":
        return ["yomie"]
    if action == "apiReflect":
        return {"scopes": ["actions"], "actions": sorted(_ANKI_ACTIONS)}
    if action == "storeMediaFile":
        return _store_media(p.get("filename"), p.get("data"), p.get("url"))
    if action == "getMediaDirPath":
        return "/audio/mined"
    if action == "addNote":
        return _anki_add_note(cur, p.get("note") or {})
    if action == "addNotes":
        out = []
        for n in p.get("notes") or []:
            cur.execute("SAVEPOINT a")
            try:
                out.append(_anki_add_note(cur, n)); cur.execute("RELEASE SAVEPOINT a")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT a"); out.append(None)
        return out
    if action in ("canAddNotes", "canAddNotesWithErrorDetail"):
        res = []
        for n in p.get("notes") or []:
            f = n.get("fields") or {}
            word = _strip_html(f.get("Word", ""))
            have = word and _anki_find_word(cur, word, _strip_html(f.get("Reading", "")) or word, f)
            # In the deck but not from this episode line: still addable — adding
            # attaches the line (and then the clip) to the existing card.
            ok = bool(word) and (not have or bool(_sighting_line(cur, have, f, word)))
            res.append(ok if action == "canAddNotes" else
                       ({"canAdd": True} if ok else {"canAdd": False, "error": "cannot create note because it is a duplicate"}))
        return res
    if action in ("findNotes", "findCards"):
        return _anki_find(cur, p.get("query"))
    if action in ("notesInfo", "cardsInfo"):
        info = _anki_note_info(cur, p.get("notes") or p.get("cards") or [])
        if action == "cardsInfo":
            return [{"cardId": i["noteId"], "note": i["noteId"], "deckName": "Yomie", **i} for i in info]
        return info
    if action == "updateNoteFields":
        _anki_update(cur, p.get("note") or {})
        return None
    if action in ("guiBrowse", "guiSelectedNotes"):
        return []
    if action in ("guiBrowseNote", "guiEditNote", "sync", "addTags", "suspend", "unsuspend"):
        return None
    if action == "guiAddCards":                  # asbplayer's "open in Anki" mode: just add it
        return _anki_add_note(cur, p.get("note") or {})
    if action in ("cardsModTime", "notesModTime"):
        ids = p.get("cards") or p.get("notes") or []
        k = "cardId" if action == "cardsModTime" else "noteId"
        import time as _t
        return [{k: i, "mod": int(_t.time())} for i in ids]
    if action == "areSuspended":
        return [False for _ in p.get("cards") or []]
    if action in ("createDeck", "createModel"):
        return 1
    if action == "multi":
        out = []
        # Each sub-action answers in its own API version (default 4 → bare result);
        # Yomitan's batched duplicate check expects bare arrays.
        for a in p.get("actions") or []:
            v = a.get("version", 4)
            try:
                r = _anki_action(cur, a.get("action"), a.get("params") or {}, v)
                out.append({"result": r, "error": None} if v >= 5 else r)
            except Exception as e:
                out.append({"result": None, "error": str(e)} if v >= 5 else {"error": str(e)})
        return out
    raise ValueError(f"unsupported action: {action}")


_ANKI_ACTIONS = {"version", "requestPermission", "deckNames", "modelNames", "deckNamesAndIds",
                 "modelNamesAndIds", "modelFieldNames", "getTags", "apiReflect", "storeMediaFile",
                 "getMediaDirPath", "addNote", "addNotes", "canAddNotes", "canAddNotesWithErrorDetail",
                 "findNotes", "findCards", "notesInfo", "cardsInfo", "updateNoteFields", "guiBrowse",
                 "guiSelectedNotes", "guiBrowseNote", "guiEditNote", "sync", "addTags", "multi",
                 "guiAddCards", "cardsModTime", "notesModTime", "areSuspended", "createDeck", "createModel"}
_ANKI_CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*",
              "Access-Control-Allow-Methods": "POST, OPTIONS"}


@app.options("/ankiconnect")
def ankiconnect_preflight():
    return JSONResponse(None, headers=_ANKI_CORS)


@app.post("/ankiconnect")
async def ankiconnect(request: Request):
    import hmac
    try:
        req = json.loads(await request.body() or b"{}")
    except Exception:
        return JSONResponse({"result": None, "error": "invalid JSON"}, headers=_ANKI_CORS)
    action, params, ver = req.get("action"), req.get("params") or {}, req.get("version", 4)
    note = params.get("note") or {}
    print(f"ankiconnect {action}" + (f" {params.get('query')!r}" if "query" in params else "")
          + (f" id={note.get('id')} fields={sorted((note.get('fields') or {}).keys())}"
             f" media={[k for k in ('audio', 'picture') if note.get(k)]}" if note else "")
          + (f" {params.get('filename')}" if action == "storeMediaFile" else ""), flush=True)

    def reply(result, error=None):
        # Clients on API version < 5 (Yomitan uses 2) get the bare result.
        body = {"result": result, "error": error} if (ver or 0) >= 5 else (result if error is None else {"error": error})
        return JSONResponse(body, headers=_ANKI_CORS)

    if action != "requestPermission" and not hmac.compare_digest(str(req.get("key") or ""), _anki_key()):
        return reply(None, "valid api key must be provided")

    def run():
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                result = _anki_action(cur, action, params)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            release_conn(conn)
    try:
        from starlette.concurrency import run_in_threadpool
        return reply(await run_in_threadpool(run))
    except Exception as e:
        return reply(None, str(e))


app.mount("/", StaticFiles(directory="static", html=True), name="static")
