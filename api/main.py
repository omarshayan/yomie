import sys
import os
import json
from pathlib import Path
from datetime import datetime, timezone
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI, HTTPException, Request, Form
from fastapi.responses import StreamingResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import psycopg2
import psycopg2.extras
from lib.db import get_conn, release_conn, load_next_arc_episode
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
        cur.execute("SELECT rtk_index, description FROM primitive_introductions")
        _PI = {r["rtk_index"]: r["description"] for r in cur.fetchall()}
        cur.execute("SELECT item_key, state, due_at, last_review, scheduled_days, reps, lapses FROM cards WHERE card_type='kanji'")
        _KCARDS = {r["item_key"]: dict(r) for r in cur.fetchall()}
    release_conn(conn)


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
    conn.commit()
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
    pitch_accent: int | None = None
    sentence_plain: str = ""
    sentence_html: str = ""
    sentence_audio_url: str = ""
    sentence_breakdown: str = ""
    kanji_entries: list = []
    passage_id: str = ""
    sentence_idx: int = -1


@app.get("/api/vocab/added")
def get_added_vocab():
    """Return {item_key: card_id} so the frontend can both check membership and
    delete by id when toggling Add → Remove."""
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT id, item_key FROM cards WHERE card_type = 'vocab'")
        out = {row[1]: row[0] for row in cur.fetchall()}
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


@app.post("/api/vocab/add")
def vocab_add(body: VocabAddRequest):
    front_word = body.base if body.base else body.surface

    # Auto-fill base_reading / base_definition for inflected words
    base_reading, base_definition = _fill_base_fields(
        body.base, body.surface, body.base_reading, body.base_definition
    )

    card_data = {
        "surface": body.surface,
        "reading": body.reading,
        "definition": body.definition,
        "base": body.base,
        "base_reading": base_reading,
        "base_definition": base_definition,
        "pitch_accent": body.pitch_accent,
        "sentence_plain": body.sentence_plain,
        "sentence_html": body.sentence_html,
        "sentence_audio_url": body.sentence_audio_url,
        "sentence_breakdown": body.sentence_breakdown,
        "kanji_entries": body.kanji_entries,
        "passage_id": body.passage_id,
        "sentence_idx": body.sentence_idx,
    }
    conn = get_conn()
    card = new_card()
    with conn.cursor() as cur:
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
    return {"ok": True, "item_key": front_word}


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
        with client.messages.stream(
            model=model_name,
            max_tokens=400,
            temperature=1.0,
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
    rtk_index = body.get("rtk_index")
    description = body.get("description", "").strip()
    if not rtk_index:
        raise HTTPException(status_code=400, detail="rtk_index required")
    conn = get_conn()
    with conn.cursor() as cur:
        if description:
            cur.execute("""
                INSERT INTO primitive_introductions (rtk_index, description)
                VALUES (%s, %s)
                ON CONFLICT (rtk_index) DO UPDATE SET description = EXCLUDED.description, updated_at = NOW()
            """, (rtk_index, description))
            _PI[rtk_index] = description
        else:
            cur.execute("DELETE FROM primitive_introductions WHERE rtk_index = %s", (rtk_index,))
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


@app.get("/api/arc/status")
def arc_status():
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from generate import ARC_EPISODES
    conn = get_conn()
    next_ep = load_next_arc_episode(conn)
    release_conn(conn)
    if next_ep >= len(ARC_EPISODES):
        return {"complete": True, "total": len(ARC_EPISODES)}
    slug, scene, is_dialogue = ARC_EPISODES[next_ep]
    return {
        "complete": False,
        "next_episode": next_ep,
        "slug": slug,
        "scene": scene,
        "is_dialogue": is_dialogue,
        "total": len(ARC_EPISODES),
    }


import threading, time

_GEN_STATE = {
    "running": False,
    "stage": None,
    "started_at": None,
    "episode": None,
    "passage_id": None,
    "error": None,
    "log": "",
}
_GEN_LOCK = threading.Lock()


def _run_generation():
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
            passage_id = gen_mod.run()
        if passage_id:
            _GEN_STATE["passage_id"] = passage_id
            _GEN_STATE["stage"] = "Done"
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
def generate_next():
    with _GEN_LOCK:
        if _GEN_STATE["running"]:
            return {"already_running": True, **_GEN_STATE}
        # Reset state and start
        _conn = get_conn()
        try:
            next_ep = load_next_arc_episode(_conn)
        finally:
            release_conn(_conn)
        _GEN_STATE.update(
            running=True,
            stage="Loading",
            started_at=time.time(),
            episode=next_ep + 1,
            passage_id=None,
            error=None,
            log="",
        )
    threading.Thread(target=_run_generation, daemon=True).start()
    return {"started": True, **_GEN_STATE}


@app.get("/api/generate/status")
def generate_status():
    s = dict(_GEN_STATE)
    if s["started_at"]:
        s["elapsed_seconds"] = int(time.time() - s["started_at"])
    return s


@app.get("/api/passages")
def list_passages():
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, raw_text, generated_at, kanji_coverage, title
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


@app.get("/api/passages/{passage_id}")
def get_passage(passage_id: str):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, raw_text, tokens, generated_at, kanji_coverage, grammar_tags,
                   title, sentence_breakdowns, audio_url, sentence_audio_urls,
                   sentence_speakers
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
            SELECT id, item_key, state, due_at, reps, lapses, scheduled_days, card_data
            FROM cards WHERE card_type = 'vocab'
            ORDER BY id DESC
        """)
        rows = cur.fetchall()
    release_conn(conn)
    return [dict(r) for r in rows]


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
    """Return cards due for review, sorted by most overdue first."""
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT c.id, c.card_type, c.item_key, c.due_at, c.state,
                   c.stability, c.difficulty, c.reps, c.lapses, c.step,
                   c.card_data,
                   kk.keyword, kk.story, kk.rtk_index,
                   kd.story AS rtk_story, kd.primitive_desc, kd.keyword AS rtk_keyword,
                   kd.alternative_kanji, kd.stroke_count
            FROM cards c
            LEFT JOIN known_kanji kk ON c.card_type = 'kanji' AND kk.character = c.item_key
            LEFT JOIN kanji_data kd ON c.card_type = 'kanji' AND kd.character = c.item_key
            WHERE c.due_at < (((NOW() AT TIME ZONE 'America/New_York' - INTERVAL '4 hours')::date + INTERVAL '1 day' + INTERVAL '4 hours') AT TIME ZONE 'America/New_York')
            AND (%s = '' OR c.card_type = %s)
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

    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, card_type, due_at, last_review, stability, difficulty, state,
                   reps, lapses, step, elapsed_days, scheduled_days
            FROM cards
            WHERE (%s = '' OR card_type = %s)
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
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    COUNT(*) FILTER (WHERE due_at < (((NOW() AT TIME ZONE 'America/New_York' - INTERVAL '4 hours')::date + INTERVAL '1 day' + INTERVAL '4 hours') AT TIME ZONE 'America/New_York')) AS due_now,
                    COUNT(*) FILTER (WHERE due_at < (((NOW() AT TIME ZONE 'America/New_York' - INTERVAL '4 hours')::date + INTERVAL '1 day' + INTERVAL '4 hours') AT TIME ZONE 'America/New_York') AND card_type = 'kanji') AS kanji_due,
                    COUNT(*) FILTER (WHERE due_at < (((NOW() AT TIME ZONE 'America/New_York' - INTERVAL '4 hours')::date + INTERVAL '1 day' + INTERVAL '4 hours') AT TIME ZONE 'America/New_York') AND card_type = 'vocab') AS vocab_due,
                    COUNT(*) FILTER (WHERE state = 'review') AS mature,
                    COUNT(*) FILTER (WHERE state = 'learning') AS learning,
                    COUNT(*) FILTER (WHERE card_type = 'kanji') AS kanji_total,
                    COUNT(*) FILTER (WHERE card_type = 'vocab') AS vocab_total
                FROM cards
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
                last_review = %s, step = %s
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
    """Push card's due date to tomorrow without affecting FSRS state."""
    card_id = body.get("card_id")
    if not card_id:
        raise HTTPException(status_code=400, detail="card_id required")
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE cards SET due_at = NOW() + INTERVAL '1 day' WHERE id = %s",
            (card_id,)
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
        })
    return {"total": total, "page": page, "per_page": per_page, "items": items}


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
            "SELECT id, state, due_at, reps, lapses, stability FROM cards WHERE card_type='kanji' AND item_key=%s",
            (character,)
        )
        row = cur.fetchone()
        if row:
            card = dict(row)
    release_conn(conn)

    return {
        "character":    kk.get("character") or kd.get("character"),
        "rtk_index":    rtk_index,
        "rtk_keyword":  kd.get("keyword"),
        "rtk_story":    kd.get("story"),
        "primitive_desc": kd.get("primitive_desc"),
        "keyword":      kk.get("keyword"),
        "story":        kk.get("story"),
        "date_unlocked": kk.get("date_unlocked"),
        "user_primitives": kk.get("user_primitives") or [],
        "card_id":      card.get("id"),
        "card_state":   card.get("state"),
        "due_at":       card.get("due_at"),
        "reps":         card.get("reps"),
        "lapses":       card.get("lapses"),
        "stability":    card.get("stability"),
    }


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
    return {"ok": True, "character": body.character}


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

    def stream():
        with client.messages.stream(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            system=system,
            messages=messages,
        ) as s:
            for text in s.text_stream:
                yield text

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


app.mount("/", StaticFiles(directory="static", html=True), name="static")
