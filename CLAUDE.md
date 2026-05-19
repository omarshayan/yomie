# Nihongo Reader (Yomie) — Project Bible

## What this is

A Japanese reading app that generates passages using **only kanji the user already knows**, synced live from their Anki RTK deck. The core loop: learn kanji in Anki → passages automatically become more complex → vocabulary grows naturally through reading context → words get added back to Anki with sentence context, audio, and furigana. No word lists. No textbook sentences. Just comprehensible input calibrated exactly to the user's current level.

Built for one user: **Omar** (Japanese name: **Shaya / シャヤ**), who is:
- ~956 cards into RTK using "Remembering the Kanji 1, 6th edition (2200 kanji)" (unsuspending incrementally)
- Targeting conversational Japanese by October (trip to Japan booked)
- Using this app instead of Kaishi 1.5k — vocab comes entirely from this system
- No grammar Anki deck — grammar is absorbed through reading + hover card explanations

---

## Stack

| Layer | Choice |
|---|---|
| Frontend | Plain HTML/CSS/JS — no framework |
| API server | FastAPI (Python), running locally on port 8000 |
| Database | Railway Postgres (via `DATABASE_URL` env var) |
| Audio | Google Cloud Neural2 TTS (`ja-JP-Neural2-B`), stored locally in `static/audio/` |
| AI | Anthropic API — `claude-sonnet-4-5` for generation, annotation, breakdowns |
| Anki bridge | AnkiConnect (localhost:8765) — add notes, store media |
| Sync | `scripts/sync.py` — pulls Anki RTK kanji + keywords into Postgres |

Audio is served by FastAPI's StaticFiles mount — no external object storage yet.

---

## Architecture

```
LOCAL MACHINE
─────────────
Anki + AnkiConnect (port 8765)
    ↓
scripts/sync.py
  - findCards in RTK deck (-is:suspended)
  - extracts character, Heisig Number, Keyword from each note
  - upserts to known_kanji table

POSTGRES (Railway)
──────────────────
known_kanji
  character (PK), rtk_index, keyword, date_unlocked

passages
  id (uuid PK), raw_text, tokens (jsonb), generated_at,
  kanji_coverage (text[]), grammar_tags (jsonb), title,
  sentence_breakdowns (jsonb), audio_url, sentence_audio_urls (jsonb),
  arc_episode (int)

added_words
  surface (PK), added_at

FASTAPI SERVER (api/main.py, port 8000)
────────────────────────────────────────
GET  /api/passages          list all passages (id, raw_text, title, generated_at, kanji_coverage)
GET  /api/passages/{id}     full passage (tokens, breakdowns, audio URLs, etc.)
GET  /api/kanji             map of char → {rtk_index, keyword} for all known kanji
GET  /api/arc/status        next episode info (next_episode, slug, scene, total, complete)
POST /api/generate          trigger generation of next arc episode (~60s, runs in thread pool)
GET  /api/anki/added        list of surfaces already added to Anki (from added_words table)
POST /api/anki/add          create Anki note with audio, furigana sentence, kanji tags

STATIC FRONTEND (static/)
──────────────────────────
index.html    passage list + "Generate Ep. N" button
passage.html  reading view — the core experience
style.css     all styles
audio/        TTS files: {passage_id}/full.mp3, {passage_id}/s0.mp3, s1.mp3 ...
```

---

## The Visitor Arc

Every passage is an episode of a first-person travel journal. The narrator is **Shaya (シャヤ)**, a young American on his first trip to Japan — observant, slightly uncertain, genuinely curious. Written in past tense as if recounting the day. Specific sensory details, small honest moments.

Generation auto-advances through 20 ordered episodes. Each episode has access to the previous 3 passages as context for natural callbacks.

```
Ep.  1 — arrival          Narita airport, passport control, first steps
Ep.  2 — narita-express   Train into Tokyo, rice fields, suburbs
Ep.  3 — hotel-checkin    Small room, key card, slippers by the door
Ep.  4 — konbini-first    Rows of onigiri, quiet efficiency
Ep.  5 — evening-walk     Vending machines, a cat, smell of something frying
Ep.  6 — first-morning    Up early, jetlagged, cool air before the city wakes
Ep.  7 — coffee-shop      Thick toast, watching the street through glass
Ep.  8 — subway-first     IC card, silence in the car, everyone on phones
Ep.  9 — shrine-visit     Stone gate, washing hands, gravel underfoot
Ep. 10 — ramen-shop       Ticket machine, counter seat, the first bowl
Ep. 11 — shotengai        Covered shopping street, old shops, yakitori smell
Ep. 12 — depachika        Department store basement food hall
Ep. 13 — vending-machine  Choosing between ten cold drinks on a warm afternoon
Ep. 14 — izakaya-night    Loud, warm, small dishes arriving, cold beer
Ep. 15 — onsen            Changing room ritual, heat, strange quiet
Ep. 16 — day-trip         Smaller town, shorter platform, slower pace
Ep. 17 — getting-lost     No signal, figuring out which way the hotel is
Ep. 18 — sushi-counter    Watching the chef's hands, ordering by pointing
Ep. 19 — last-morning     Packing slowly, one more walk, noticing things
Ep. 20 — heading-home     City passing in reverse, already becoming memory
```

---

## Kanji Constraint — The Load-Bearing Piece

Every word in every passage must have **all** of its kanji in the user's known set. Not "at least one" — ALL. Zero soft violations accepted (`SOFT_VIOLATION_LIMIT = 0`).

**Three-phase generation:**

**Phase 1 — Scout vocabulary**
Ask Claude to list 40 safe words for the scene. Claude is instructed to be conservative: if uncertain whether a word's kanji are all approved, use kana-only or skip it.

**Phase 2 — Validate**
Python scans every word in the scouted list character by character against `known_set`. Anything with an unknown kanji is dropped. The surviving list becomes the word pool for generation.

**Phase 3 — Generate + repair loop**
Claude writes the passage using the validated word pool. Python then scans the output:
- If clean: done
- If violations: surgical repair prompt naming exact word + unknown kanji + containing sentence
- If still failing after 2 repair attempts: full regeneration from scratch (max 2 regenerations)
- Loop runs up to `MAX_REPAIRS = 5` total

**Repair prompt framing:**
> "The word 電話 contains 話 which is not in the known kanji set. Rewrite this sentence to avoid using 話. Do NOT substitute kana (でんわ is not acceptable). Change what is being described so the same kanji restriction is satisfied naturally."

**Scan implementation (`lib/kanji.py`):**
```python
KANJI_RANGE = set(range(0x4E00, 0x9FFF + 1))

def find_violations(text, known_set):
    violations = []
    for word in tokenize(text):  # regex: CJK runs
        unknown = [k for k in get_kanji(word) if k not in known_set]
        if unknown:
            violations.append({'word': word, 'unknown_kanji': unknown})
    return violations
```

---

## Token Annotation Schema

Every token annotated at generation time by Claude. Hover card is a pure lookup — zero API calls. All annotation happens in `scripts/generate.py → annotate_text()`.

```json
{
  "surface":      "落ち着いている",
  "base":         "落ち着く",
  "reading":      "おちついている",
  "pos":          "verb",
  "definition":   "to settle down, to calm down",
  "pitch_accent": 0,
  "concept_tag":  "te-iru-resultant",
  "grammar_note": "ている as RESULTANT STATE — the settling completed, the calm is what remains.",
  "steps": [
    {
      "from":   "落ち着く",
      "to":     "落ち着いて",
      "rule":   "u-verb te-form",
      "detail": "て puts 落ち着く into its conjunctive state — suspended, incomplete, handed off to what follows. く → いて."
    },
    {
      "from":   "落ち着いて",
      "to":     "落ち着いている",
      "rule":   "て + いる (resultant state)",
      "detail": "いる attaches to the suspended て-form. For 落ち着く (a change-of-state verb), ている means the change completed and the result persists — not ongoing activity. The calm is the state left behind by the settling."
    }
  ]
}
```

**Steps rules — each step must answer three questions:**
1. What is this form structurally?
2. Why is it allowed to attach here?
3. What does it contribute (meaning/property)?

**Grammar framing: always Cure Dolly style**
- が marks the *true grammatical subject*, always
- は is a *topic marker* — sits outside the logical subject-object-verb engine
- Zero pronoun ∅が is a real grammatical element, name it explicitly
- ている has two readings — always disambiguate (ongoing action vs resultant state)
- を has two roles — always disambiguate (object vs path traversal)
- ていく = action moving away from now (forward in time/space)
- てくる = action that has been building and arrives toward now
- たい is a *feeling adjective* grammatically, not just "want to"

---

## Word Card (Hover Card) Spec

Displayed when user taps any word. Right sidebar on desktop (≥700px), bottom sheet on mobile.

**Layout (top to bottom):**
1. **× close button** (desktop only)
2. **Surface form** (large) + reading + POS tag + ▶ pronounce button (Web Speech API)
3. **RTK kanji tags** — one tag per kanji in the word: `[字 #419 Wither]` style
4. **Definition**
5. **Base form** — shown as `← 落ち着く` if surface is inflected
6. **Pitch accent** — `Pitch: ⓪ — flat (heiban)`
7. **Conjugation steps** — each step: `[from] → [to]` then rule name + detailed explanation
8. **Grammar note** — structural role of this specific token in this specific sentence
9. **+ Add to Anki** button

Sentence breakdown (≡ button at end of each sentence): replaces word card content with pre-generated Cure Dolly-style breakdown. Shows STRUCTURE / HOW IT WORKS / PLAIN ENGLISH.

---

## Grammar — No Anki Deck

Grammar is NOT added to Anki. Rationale: grammar points aren't recalled, they're recognized. The hover card explains every grammar construction in depth on demand. The generation system biases toward underexposed grammar structures naturally through the `grammar_tags` feedback loop. SRS on top of that is friction without payoff.

If a specific structure never clicks after repeated exposure, a single *sentence* card (not a definition card) is acceptable as a rescue tool — but this is not the default.

---

## TTS Spec

- Voice: `ja-JP-Neural2-B` (Neural2-C as fallback), speaking rate 0.95
- Generated at passage creation: full passage + per-sentence segments
- Stored locally: `static/audio/{passage_id}/full.mp3`, `s0.mp3`, `s1.mp3`, ...
- Served by FastAPI StaticFiles
- Slow mode toggle: `audio.playbackRate = 0.7`
- Per-word pronunciation: Web Speech API (no file needed, instant)

**Anki audio:**
When adding a word to Anki, the API:
1. Generates word audio via TTS (speaking_rate 0.9) → `storeMediaFile` into Anki as `yomie_{surface}.mp3`
2. Reads existing sentence audio from disk → `storeMediaFile` as `yomie_{passage_id}_s{n}.mp3`
3. Embeds `[sound:filename.mp3]` in Front (word) and Back (sentence) fields

---

## Add to Anki — Current Implementation

**Deck:** `Nihongo Reader Vocab` (auto-created if missing)
**Model:** Basic (Front / Back)
**Tags:** `nihongo-reader`
**Duplicate prevention:** `allowDuplicate: false` in AnkiConnect + `added_words` table in Postgres

**Front field:**
```
{surface}[sound:yomie_{surface}.mp3]
```

**Back field (HTML):**
```
{reading}                          ← large serif font
← {base}                           ← shown only if inflected
{definition}
{char} #{rtk_index} {keyword} ...  ← one entry per kanji in the word
「{sentence with ruby furigana}」[sound:yomie_{passage_id}_s{n}.mp3]
```

**Added state persistence:** `added_words` table in Postgres. Loaded on every page open via `GET /api/anki/added`. Works across browsers and devices.

---

## Sync Script (`scripts/sync.py`)

```
Anki deck: "Remembering the Kanji 1, 6th edition (2200 kanji)"
Fields:    Kanji → character, Heisig Number → rtk_index, Keyword → keyword
Query:     deck:"..." -is:suspended
```

Upserts to `known_kanji (character, rtk_index, keyword)` on conflict. Also marks mature vocab (interval ≥ 21 days) in `vocab_exposure.anki_mature`.

Run: `python scripts/sync.py`
Probe (inspect fields): `python scripts/sync.py --probe`

---

## Generation Pipeline (`scripts/generate.py`)

```
MODEL = "claude-sonnet-4-5"
MAX_REPAIRS = 5
SOFT_VIOLATION_LIMIT = 0
```

**CLI:**
```
python scripts/generate.py              # next arc episode
python scripts/generate.py --episode N  # specific episode (0-indexed)
python scripts/generate.py --dry-run    # print without saving
```

**Or via the web UI:** "Generate Ep. N" button on the home page → `POST /api/generate`

**Full pipeline:**
1. Load known kanji set + recent grammar tags from DB
2. Determine next arc episode (`load_next_arc_episode`)
3. Load last 3 passages as continuity context
4. Scout vocabulary (Claude) → validate (Python)
5. Generate passage (Claude, first-person Shaya-narrator, kanji-constrained)
6. Repair loop until clean or abort
7. Generate title (deterministic: `"Ep. N — Slug Title"`)
8. Annotate all tokens (Claude, Cure Dolly style)
9. Generate per-sentence breakdowns (Claude, pre-cached)
10. Save to DB (passage + arc_episode)
11. Generate TTS audio (full + per-sentence)
12. Update DB with audio URLs

---

## Reading View Features

- **Furigana toggle** — ruby tags, on by default
- **Word gaps toggle** — `margin-right: 0.35em` + underline per token
- **▶ Play** — full passage audio (hidden if no audio)
- **▶ per sentence** — individual sentence audio buttons
- **Slow toggle** — 0.7x playback rate
- **Word tap** → right sidebar card with full annotation
- **≡ per sentence** → sentence breakdown (pre-generated, instant)
- **Escape** → close card

---

## Grammar Biasing

Each passage records `grammar_tags: {concept_tag: count}` e.g. `{"te-iru-resultant": 2, "te-iku": 1}`. The last 10 passages are aggregated. Generation prompt biases toward tags seen fewer than 3 times recently. Never forces grammar — subordinate to naturalness.

Grammar pool: `te-iru-ongoing`, `te-iru-resultant`, `te-iku`, `te-kuru`, `nagara`, `tai`, `temo`, `tara`, `node`, `ba`

---

## What Is Not Built Yet

- Vocab exposure tracking (counting how many times a word has appeared before adding)
- Passage browser sorting by recently unlocked kanji
- Unread indicator on passages
- JMdict integration (definitions currently Claude-generated)
- Kanjium integration (pitch accent currently Claude-generated)
- Remote hosting / Railway deploy (currently local only)
- Anki → app sync for mature vocab

---

## Key Files

```
nihongo/
├── CLAUDE.md
├── api/
│   └── main.py              FastAPI app — all API endpoints
├── lib/
│   ├── db.py                Postgres helpers (get_conn, save_passage, load_*, etc.)
│   ├── kanji.py             Kanji scan, violation detection, sentence splitting
│   └── tts.py               Google Cloud Neural2 TTS, synthesize_word()
├── scripts/
│   ├── generate.py          Full generation pipeline + arc episodes list
│   └── sync.py              Anki → Postgres kanji sync
├── static/
│   ├── index.html           Passage list + generate button
│   ├── passage.html         Reading view — the core experience
│   ├── style.css            All styles
│   └── audio/               TTS files (gitignored)
├── .env                     DATABASE_URL, ANTHROPIC_API_KEY, GOOGLE_APPLICATION_CREDENTIALS
└── google-credentials.json  Google Cloud service account for TTS
```

**Start the server:**
```
.venv/bin/uvicorn api.main:app --reload --port 8000
```
