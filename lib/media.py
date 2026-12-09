"""Shows to watch: Japanese subtitle files turned into annotated, browsable episodes.

An episode is the passage experience applied to a real show — every line tokenized and
annotated by the same annotator passages use (hover cards, conjugation steps, grammar
notes), plus what a passage doesn't need: a timestamp, the speaker's name, an English
translation, and a short "what's going on" summary per scene. Breakdowns are written
on demand (≡) and cached — most lines never need one.

Lines are the unit, not sentences: subtitles have no 。, and a line is what you see on
screen and what asbplayer sends when it mines.
"""
import json
import re
import threading

SHOW_STATE = {"running": False, "episode": None, "stage": "", "error": None}
_LOCK = threading.Lock()

CHUNK_LINES = 22          # lines per annotation call (~5 min each, run in parallel)
WORKERS = 5
CONTENT_POS = {"noun", "verb", "i-adj", "na-adj", "adverb"}

# ── Parsing ───────────────────────────────────────────────────────────────────

_LABEL = re.compile(r"^（([^（）]{1,20})）")
_FURI = re.compile(r"([一-鿿々〆ヶ]+)\(([ぁ-んァ-ンー]+)\)")
# Breath, laughter and effort sounds — shown, but not annotated or translated.
_GRUNT = re.compile(r"^[ハハァはぁんっッうぐふフほホおオあアえへヘひヒくクむムぬ～ー…、。！？!?\s]+$")


def _ts(s):
    h, m, rest = s.strip().split(":")
    sec, ms = rest.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


def _furigana(text, hints):
    def keep(m):
        hints[m.group(1)] = m.group(2)
        return m.group(1)
    return _FURI.sub(keep, text)


def parse_srt(raw: str):
    """SRT text → (lines, reading_hints).

    Each line: {i, start, end, speaker, text, kind}. kind is 'line' (dialogue,
    annotated), 'sfx' (a sound description — （風の音）), 'song' (♪) or 'filler'
    (ハァ ハァ). Japanese CC subtitles mark a speaker change with （name） at the start
    of a line; an unlabelled line continues the previous speaker. A line ending in ―
    runs on into the next cue, so the two are joined."""
    raw = raw.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    hints, out = {}, []
    speaker = ""
    for block in re.split(r"\n\s*\n", raw.strip()):
        rows = [r for r in block.split("\n") if r.strip()]
        t = next((k for k, r in enumerate(rows) if "-->" in r), None)
        if t is None:
            continue
        a, b = rows[t].split("-->")
        start, end = _ts(a), _ts(b.split()[0])
        body = [_furigana(r.strip(), hints) for r in rows[t + 1:]]
        # Split the cue into (speaker, text) segments.
        segs = []
        for k, r in enumerate(body):
            m = _LABEL.match(r)
            rest = r[m.end():].strip() if m else r
            if m and not rest:
                # A label alone on its row: a speaker if dialogue follows unlabelled,
                # otherwise a sound description.
                nxt = body[k + 1] if k + 1 < len(body) else ""
                if nxt and not _LABEL.match(nxt):
                    speaker = m.group(1)
                else:
                    segs.append(("", m.group(1), "sfx"))
                continue
            if m:
                speaker = m.group(1)
            if segs and segs[-1][0] == speaker and segs[-1][2] == "line" and not m:
                segs[-1] = (speaker, segs[-1][1] + " " + rest, "line")
            else:
                segs.append((speaker, rest, "line"))
        for spk, text, kind in segs:
            text = re.sub(r"\s+", " ", text.replace("　", " ")).strip()
            if kind == "line":
                if "♪" in text:
                    kind = "song"
                elif _GRUNT.match(text):
                    kind = "filler"
            prev = out[-1] if out else None
            if (prev and prev["kind"] == "line" and kind == "line" and prev["text"].endswith("―")
                    and prev["speaker"] == spk):
                prev["text"] = prev["text"].rstrip("―") + " " + text
                prev["end"] = end
                continue
            out.append({"start": round(start, 2), "end": round(end, 2),
                        "speaker": spk if kind != "sfx" else "", "text": text, "kind": kind})
    for i, ln in enumerate(out):
        ln["i"] = i
        if ln["kind"] == "line":
            ln["text"] = ln["text"].rstrip("―")
    return out, hints


def norm(s: str) -> str:
    """For matching a mined sentence to a line: no labels, readings, spaces or punctuation."""
    s = re.sub(r"（[^（）]*）|\([^()]*\)", "", s or "")
    return re.sub(r"[\s、。！？!?…―～〜ー・「」『』…]", "", s)


# ── Storage ───────────────────────────────────────────────────────────────────

def ensure_table(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS media_episodes (
                id serial PRIMARY KEY,
                show text NOT NULL,
                number int NOT NULL,
                title text,
                lines jsonb NOT NULL,
                hints jsonb,
                scenes jsonb,
                summary text,
                tokens jsonb,
                line_pitch jsonb,
                breakdowns jsonb NOT NULL DEFAULT '{}',
                status text NOT NULL DEFAULT 'new',
                progress jsonb,
                error text,
                created_at timestamptz DEFAULT NOW(),
                prepared_at timestamptz,
                UNIQUE (show, number)
            )""")
    conn.commit()


def import_episode(conn, show, number, srt_text):
    lines, hints = parse_srt(srt_text)
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO media_episodes (show, number, lines, hints)
            VALUES (%s, %s, %s::jsonb, %s::jsonb)
            ON CONFLICT (show, number) DO UPDATE
              SET lines = EXCLUDED.lines, hints = EXCLUDED.hints
              WHERE media_episodes.status = 'new'
            RETURNING id""",
            (show, number, json.dumps(lines, ensure_ascii=False), json.dumps(hints, ensure_ascii=False)))
        row = cur.fetchone()
    conn.commit()
    return row and row[0], len(lines)


# ── Preparation ───────────────────────────────────────────────────────────────

def _gen():
    import sys
    from pathlib import Path
    p = str(Path(__file__).parent.parent / "scripts")
    if p not in sys.path:
        sys.path.insert(0, p)
    import generate
    return generate


MEDIA_RULES = """
═══ THIS TEXT IS ANIME DIALOGUE ═══
Friends talking casually; one character speaks Kansai dialect; a narrator explains
camping. Lines are "Name：text" — the name is a label, never a token. Spaces separate
phrases the way subtitles do; they are not tokens.
- Character names inside the dialogue (しまりん, なでしこ, 斉藤さん) are tokens: pos "noun",
  definition "(name) …" with who it is if clear. さん/ちゃん are separate tokens.
- Casual contractions stay ONE token with the verb chain: てる (= ている), ちゃう/ちゃった
  (= てしまう), とく (= ておく), なきゃ (= なければ), んだ/のだ, じゃん, っす. The steps MUST
  name the full form it contracts and why the short form is used.
- Kansai dialect (ほんま, ええ, 〜へん/ひん negative, や copula, sentence-final で/わ,
  あんま, めっちゃ, あかん, せやな, しとる/とる): the definition starts "(Kansai)" and gives
  the standard Tokyo form, e.g. "(Kansai) really — standard 本当"; base stays the dialect
  word; grammar_note says what the standard sentence would be.
- Stretched or clipped spellings (あったか～, 寒っ, さむ～, ホント, すげえ): base is the
  standard dictionary form (暖かい, 寒い, 本当, すごい); grammar_note explains the
  colloquial shape and its feeling.
- Interjections, laughs and sounds (えっ, うわっ, フフ, ほい, おお～): one token, pos
  "other", a short definition ("(surprised) huh?"), no steps.
- Masculine/blunt endings (だろ, ぜ, ぞ, な) and feminine/soft ones (わ, の, かしら) get a
  grammar_note naming the nuance in THIS line.
"""


def _lines_block(lines):
    out = []
    for ln in lines:
        if ln["kind"] == "song":
            continue
        tag = "[sound] " if ln["kind"] == "sfx" else ("[breath/laugh] " if ln["kind"] == "filler" else "")
        out.append(f'{ln["i"]} {ln["speaker"] or "—"}：{tag}{ln["text"]}')
    return "\n".join(out)


TRANSLATE_SYSTEM = """You help an English-speaking beginner (about 1,700 kanji, a few hundred
words, little grammar) watch a Japanese anime with Japanese subtitles. He wants to really
understand what is going on without stopping on every line.

You get the episode's subtitle lines, numbered. Return ONLY JSON:
{
 "title": "short English episode title",
 "summary": "2-3 sentences: what this episode is about, who is who",
 "scenes": [{"start": <first line number>, "title": "3-6 words",
             "summary": "2-4 plain sentences: where we are, who is there, what happens and
                         why. Name characters the first time with a hint (Rin — the girl
                         camping alone). This is read BEFORE watching the scene."}],
 "lines": {"<number>": {"en": "natural English for this line",
                        "note": "optional — only when the line would trip him beyond
                                 vocabulary: Kansai dialect (give the standard Japanese),
                                 slang, a joke or pun, wordplay, a cultural reference, an
                                 omitted subject that isn't obvious. Most lines: omit."}}
}
Scenes: a new place, time jump, or change of who is there — usually 8-15 per episode.
Translate every numbered line except [breath/laugh] lines; [sound] lines get a short
English description. Keep translations faithful to the Japanese structure where natural
English allows it — he will compare them word by word."""


def clean_en(en: str) -> str:
    """The translator tends to write "Aoi: It really is." — the speaker is already shown."""
    return re.sub(r"^[A-Z][\w .'’-]{0,24}:\s+", "", (en or "").strip())


def translate(ep):
    g = _gen()
    msg_text = _lines_block(ep["lines"])
    hints = ", ".join(f"{k}({v})" for k, v in (ep.get("hints") or {}).items())
    with g.client.messages.stream(
        model=g.MODEL_HARD, max_tokens=48000, system=TRANSLATE_SYSTEM,
        messages=[{"role": "user", "content":
                   f"{ep['show']}, episode {ep['number']}.\nName readings: {hints}\n\n{msg_text}"}],
    ) as s:
        final = s.get_final_message()
    if final.stop_reason == "max_tokens":
        raise RuntimeError("translation hit max_tokens")
    raw = "".join(b.text for b in final.content if b.type == "text").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    return json.loads(raw)


def _align(chunk, toks):
    """Give each annotated token its line. The annotator returns one flat list for
    the chunk; walk it against the line texts, tolerating dropped punctuation and the
    odd invented token (a label, an added 。) — which are dropped."""
    out, li, cur = [], 0, 0
    for t in toks:
        s = (t.get("surface") or "").strip()
        if not s or li >= len(chunk):
            continue
        text = chunk[li]["text"]
        k = text.find(s, cur)
        if k != -1 and k - cur <= 6:
            gap = text[cur:k]
        else:
            nxt = chunk[li + 1]["text"] if li + 1 < len(chunk) else None
            k2 = nxt.find(s) if nxt else -1
            if k2 == -1 or k2 > 3:
                continue
            li, cur, k, gap = li + 1, 0, k2, nxt[:k2]
            text = nxt
        t["surface"] = s
        t["line"] = chunk[li]["i"]
        if " " in gap and cur > 0:
            t["gap"] = True
        out.append(t)
        cur = k + len(s)
    return out


def _coverage(chunk, toks):
    worst = 1.0
    for ln in chunk:
        chars = len(re.sub(r"\s", "", ln["text"]))
        got = sum(len(t["surface"]) for t in toks if t["line"] == ln["i"])
        if chars:
            worst = min(worst, got / chars)
    return worst


def annotate_chunk(chunk, context_lines):
    g = _gen()
    text = "\n".join(f'{ln["speaker"] or "—"}：{ln["text"]}' for ln in chunk)
    context = "\n".join(f'{ln["speaker"] or "—"}：{ln["text"]}' for ln in context_lines)
    best = None
    for attempt in range(2):
        toks = _align(chunk, g.annotate_text(text, extra_rules=MEDIA_RULES, context=context))
        cov = _coverage(chunk, toks)
        if best is None or cov > best[0]:
            best = (cov, toks)
        if cov >= 0.7:
            break
        print(f"  chunk at line {chunk[0]['i']}: coverage {cov:.0%}, retrying")
    return best[1]


def _stem(tok):
    b = (tok.get("base") or tok.get("surface") or "").strip()
    if tok.get("pos") in ("verb", "i-adj") and len(b) > 1 and re.match(r"[ぁ-ん]", b[-1]):
        b = b[:-1]
    if len(b) < 2 and not re.search(r"[一-鿿]", b):
        return None
    return b


def _series_counts(conn, show, toks):
    with conn.cursor() as cur:
        cur.execute("SELECT number, lines FROM media_episodes WHERE show=%s", (show,))
        eps = [(n, "".join(l["text"].replace(" ", "") for l in ls)) for n, ls in cur.fetchall()]
    cache = {}
    for t in toks:
        if t.get("pos") not in CONTENT_POS:
            continue
        st = _stem(t)
        if not st:
            continue
        if st not in cache:
            cache[st] = sum(1 for _, txt in eps if st in txt)
        t["series_eps"] = cache[st]
    return len(eps)


def _save(ep_id, **cols):
    from lib.db import get_conn, release_conn
    conn = get_conn()
    try:
        sets = ", ".join(f"{k} = %s" + ("::jsonb" if k in ("lines", "scenes", "tokens", "line_pitch", "progress") else "")
                         for k in cols)
        vals = [json.dumps(v, ensure_ascii=False) if k in ("lines", "scenes", "tokens", "line_pitch", "progress") else v
                for k, v in cols.items()]
        with conn.cursor() as cur:
            cur.execute(f"UPDATE media_episodes SET {sets} WHERE id = %s", (*vals, ep_id))
        conn.commit()
    finally:
        release_conn(conn)


def load(conn, ep_id):
    import psycopg2.extras
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM media_episodes WHERE id=%s", (ep_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def prepare(ep_id, log=print):
    """Translate + scene summaries, then annotate every dialogue line. Resumable: the
    translation and each finished chunk are saved as they land, so a restart picks
    up where it stopped."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from lib.db import get_conn, release_conn
    from lib.kanji import strip_honorific_tokens
    from lib.pitch import word_accent, sentence_pitch, _token_reading

    conn = get_conn()
    try:
        ep = load(conn, ep_id)
    finally:
        release_conn(conn)
    lines = ep["lines"]
    progress = ep.get("progress") or {}

    if not progress.get("translated"):
        SHOW_STATE["stage"] = "Translating and splitting into scenes"
        log(SHOW_STATE["stage"])
        tr = translate(ep)
        for ln in lines:
            t = (tr.get("lines") or {}).get(str(ln["i"])) or {}
            ln["en"] = clean_en(t.get("en", ""))
            if t.get("note"):
                ln["note"] = t["note"]
        scenes = sorted(tr.get("scenes") or [], key=lambda s: s.get("start", 0))
        progress["translated"] = True
        _save(ep_id, lines=lines, scenes=scenes, title=tr.get("title"), summary=tr.get("summary"),
              progress=progress, status="preparing")

    dialog = [ln for ln in lines if ln["kind"] == "line"]
    chunks = [dialog[k:k + CHUNK_LINES] for k in range(0, len(dialog), CHUNK_LINES)]
    done = progress.setdefault("chunks", {})
    todo = [k for k in range(len(chunks)) if str(k) not in done]
    SHOW_STATE["stage"] = f"Annotating lines ({len(chunks) - len(todo)}/{len(chunks)} parts)"
    log(SHOW_STATE["stage"])

    def work(k):
        c = chunks[k]
        lo = max(0, dialog.index(c[0]) - 6)
        ctx = dialog[lo:dialog.index(c[-1]) + 4]
        return k, annotate_chunk(c, ctx)

    with ThreadPoolExecutor(WORKERS) as pool:
        futs = [pool.submit(work, k) for k in todo]
        for f in as_completed(futs):
            k, toks = f.result()
            done[str(k)] = toks
            _save(ep_id, progress=progress)
            SHOW_STATE["stage"] = f"Annotating lines ({len(done)}/{len(chunks)} parts)"
            log(SHOW_STATE["stage"])

    tokens = [t for k in range(len(chunks)) for t in done[str(k)]]
    strip_honorific_tokens(tokens)
    for t in tokens:
        r = _token_reading(t)
        acc = word_accent(t.get("surface"), r) if r else None
        if acc is not None:
            t["pitch_accent"], t["pitch_source"] = acc, "dict"
        elif t.get("pitch_accent") is not None:
            t["pitch_source"] = "model"
    by_line = {}
    for idx, t in enumerate(tokens):
        by_line.setdefault(t["line"], []).append(idx)
    line_pitch = []
    for ln in lines:
        ids = by_line.get(ln["i"])
        try:
            line_pitch.append(sentence_pitch([tokens[i] for i in ids], ids) if ids else None)
        except Exception:
            line_pitch.append(None)
    conn = get_conn()
    try:
        n_eps = _series_counts(conn, ep["show"], tokens)
    finally:
        release_conn(conn)
    progress.pop("chunks", None)
    progress["series_episodes"] = n_eps
    _save(ep_id, tokens=tokens, line_pitch=line_pitch, progress=progress, status="ready", error=None)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE media_episodes SET prepared_at = NOW() WHERE id=%s", (ep_id,))
        conn.commit()
    finally:
        release_conn(conn)
    log(f"Episode ready: {len(tokens)} tokens over {len(by_line)} lines")


def start_prepare(ep_id):
    """Run prepare() in a background thread; one episode at a time."""
    with _LOCK:
        if SHOW_STATE["running"]:
            return False
        SHOW_STATE.update(running=True, episode=ep_id, stage="Starting", error=None)

    def run():
        try:
            prepare(ep_id)
        except Exception as e:
            import traceback
            traceback.print_exc()
            SHOW_STATE["error"] = str(e)
            _save(ep_id, status="error", error=str(e)[:2000])
        finally:
            SHOW_STATE.update(running=False, stage="")
    threading.Thread(target=run, daemon=True).start()
    return True


# ── Breakdowns (on demand) ────────────────────────────────────────────────────

BREAKDOWN_EXTRA = """

This line is from an anime (casual speech between friends; Aoi speaks Kansai dialect).
Name contractions (てる = ている, ちゃう = てしまう …) and dialect forms explicitly and give
the standard form. If words were left out (common in speech), say what is understood."""


def line_tokens(ep, i):
    return [t for t in (ep.get("tokens") or []) if t.get("line") == i]


def breakdown(ep, i):
    g = _gen()
    lines = ep["lines"]
    ln = lines[i]
    group = line_tokens(ep, i)
    before = [l for l in lines[max(0, i - 4):i] if l["kind"] == "line"]
    ctx = "\n".join(f'{l["speaker"]}：{l["text"]}' for l in before)
    token_summary = ", ".join(f"{t['surface']} ({t.get('pos', '')})" for t in group)
    msg = g.client.messages.create(
        model=g.MODEL, max_tokens=1500, system=g.BREAKDOWN_SYSTEM + BREAKDOWN_EXTRA,
        messages=[{"role": "user", "content":
                   f"Previous lines:\n{ctx}\n\nSentence ({ln['speaker']}): {ln['text']}\n"
                   f"Tokens: {token_summary}\nTranslation for reference: {ln.get('en', '')}"}],
    )
    return msg.content[0].text.strip()


def ensure_breakdown(conn, ep_id, i):
    ep = load(conn, ep_id)
    if not ep or not (0 <= i < len(ep["lines"])):
        raise ValueError("no such line")
    have = (ep.get("breakdowns") or {}).get(str(i))
    if have:
        return have
    text = breakdown(ep, i)
    with conn.cursor() as cur:
        cur.execute("UPDATE media_episodes SET breakdowns = breakdowns || %s::jsonb WHERE id=%s",
                    (json.dumps({str(i): text}, ensure_ascii=False), ep_id))
    conn.commit()
    return text


# ── Cards ─────────────────────────────────────────────────────────────────────

def stamp(sec):
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}" if sec < 3600 else f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def source_title(ep, i):
    return f"{ep['show']} {ep['number']} · {stamp(ep['lines'][i]['start'])}"


def line_html(ep, i):
    from html import escape
    out = []
    for t in line_tokens(ep, i):
        s, r = t["surface"], t.get("reading") or ""
        pre = " " if t.get("gap") else ""
        out.append(pre + (f"<ruby>{escape(s)}<rt>{escape(r)}</rt></ruby>"
                          if r and r != s and re.search(r"[一-鿿]", s) else escape(s)))
    return "".join(out) or escape(ep["lines"][i]["text"])


def find_line(cur, sentence, word=""):
    """A mined sentence (Yomitan / asbplayer send the subtitle as shown) → (episode
    id, line index) of the prepared line it came from, or None."""
    sn = norm(sentence)
    wn = norm(word)
    if len(sn) < 2:
        return None
    cur.execute("SELECT id, lines FROM media_episodes WHERE status='ready' ORDER BY prepared_at DESC")
    best = None
    for ep_id, lines in cur.fetchall():
        for ln in lines:
            if ln["kind"] != "line":
                continue
            ln_n = norm(ln["text"])
            if len(ln_n) < 2 or not (ln_n in sn or sn in ln_n):
                continue
            score = len(ln_n) + (100 if wn and wn[:1] and (wn in ln_n or wn[:2] in ln_n) else 0)
            if best is None or score > best[0]:
                best = (score, ep_id, ln["i"])
    return best and (best[1], best[2])


# ── Line audio (TTS) ──────────────────────────────────────────────────────────
# Crunchyroll video is DRM-protected (EME): asbplayer cannot record it, so a card
# saved from an episode gets the line read by the passage voices instead. A real
# clip (asbplayer, from a local file) replaces nothing — TTS only fills an empty slot.

MALE_SPEAKERS = {"ナレーション", "管理人", "伊藤", "店員", "店主", "父", "お父さん"}


def spoken_line(ep, i):
    """The line as it should be spoken: each token surface swapped for its annotated
    reading (the annotation decides homographs, as for passages); subtitle spaces
    become pauses."""
    text = ep["lines"][i]["text"]
    out, cur = [], 0
    for t in line_tokens(ep, i):
        k = text.find(t["surface"], cur)
        if k < 0:
            continue
        out.append(text[cur:k])
        r = t.get("reading") or t["surface"]
        out.append(r if re.search(r"[一-鿿]", t["surface"]) else t["surface"])
        cur = k + len(t["surface"])
    out.append(text[cur:])
    return re.sub(r"\s+", "、", "".join(out).strip())


def line_audio(ep, i) -> str:
    """URL of the line's TTS clip, synthesizing it once."""
    import hashlib
    from pathlib import Path
    from lib.tts import _synthesize, VOICE_SHAYA, VOICE_OTHER, AUDIO_DIR
    d = AUDIO_DIR / "media" / str(ep["id"])
    f = d / f"l{i}.mp3"
    if not f.exists():
        d.mkdir(parents=True, exist_ok=True)
        voice = VOICE_SHAYA if ep["lines"][i].get("speaker") in MALE_SPEAKERS else VOICE_OTHER
        f.write_bytes(_synthesize(spoken_line(ep, i), voice=voice))
    v = hashlib.md5(f.read_bytes()).hexdigest()[:8]
    return f"/audio/media/{ep['id']}/l{i}.mp3?v={v}"


def fill_card_breakdown(card_id, ep_id, i):
    """Background: write the line's breakdown (generating it if needed) and its TTS
    clip into a card's meaning for that line, so a saved word always comes with its
    explanation and the line spoken."""
    def run():
        import time
        from lib.db import get_conn, release_conn
        time.sleep(2)            # the caller's transaction commits the card first
        conn = get_conn()
        try:
            text = ensure_breakdown(conn, ep_id, i)
            try:
                audio = line_audio(load(conn, ep_id), i)
            except Exception as e:
                print(f"line audio failed: {e}")
                audio = ""
            with conn.cursor() as cur:
                cur.execute("SELECT card_data FROM cards WHERE id=%s", (card_id,))
                row = cur.fetchone()
                if not row:
                    return
                cd = row[0]
                for m in [*(cd.get("meanings") or []), cd]:
                    if m.get("media_episode") == ep_id and m.get("media_line") == i:
                        m["sentence_breakdown"] = text
                        if audio and not m.get("sentence_audio_url"):
                            m["sentence_audio_url"] = audio
                cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s",
                            (json.dumps(cd, ensure_ascii=False), card_id))
            conn.commit()
        except Exception as e:
            print(f"card {card_id} breakdown failed: {e}")
            conn.rollback()
        finally:
            release_conn(conn)
    threading.Thread(target=run, daemon=True).start()
