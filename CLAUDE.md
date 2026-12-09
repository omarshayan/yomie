# Nihongo Reader (Yomie) — Project Bible

## What this is

A Japanese reading app that generates passages using **only kanji the user already knows**. The core loop: unlock kanji → passages get richer → vocab grows through reading → tap a word to add it to the in-app SRS → review with audio + furigana + sentence context. No word lists. No textbook sentences. Just comprehensible input calibrated to the user's exact level.

Built for one user: **Omar** (Japanese name: **Shaya / シャヤ**), working through RTK 1 (2200), targeting conversational Japanese by October. Grammar is absorbed through reading + hover-card explanations — no grammar deck.

---

## Stack

| Layer | Choice |
|---|---|
| Frontend | Plain HTML/CSS/JS — no framework |
| API | FastAPI (Python) |
| DB | Postgres (Docker container on droplet) |
| Audio | Google Cloud Neural2 TTS (`ja-JP-Neural2-C` voice) |
| AI | Anthropic API — `claude-opus-4-7` for generate/repair, `claude-sonnet-4-6` for annotation/breakdowns |
| Deploy | DigitalOcean droplet (107.170.70.224), Docker Compose: postgres + app + caddy |
| Domain | `yomie63.duckdns.org` (Caddy auto-TLS) |
| Auth | Single password gate (`APP_PASSWORD` env) → signed cookie (`SESSION_SECRET`) |

Audio is served by FastAPI's StaticFiles mount. Per-word audio is cached on disk under `static/audio/words/{md5}.mp3`, keyed by the *reading* (hiragana), not the surface form.

---

## Deployment

```
# SSH
ssh -i ~/.ssh/yomie_claude root@107.170.70.224

# Project lives at /root/yomie
# Containers:  yomie-app-1  yomie-postgres-1  yomie-caddy-1

# Standard deploy after editing files locally:
scp -i ~/.ssh/yomie_claude <file> root@107.170.70.224:/root/yomie/<file>
ssh -i ~/.ssh/yomie_claude root@107.170.70.224 \
  'cd /root/yomie && docker compose build app && docker compose up -d app'
```

Static frontend changes (`static/*.html`, `style.css`) only need an `scp` + container restart, not a rebuild — but `docker compose up -d app` is safe either way.

DB access from droplet: `docker compose exec -T postgres psql -U yomie -d yomie`.

**Browser caching.** Caddy sends `Cache-Control: no-cache` for `/`, `*.html`, `*.js`,
`*.css`, so every load revalidates (a 304 when unchanged). Without it browsers guessed
their own freshness and kept a days-old `goal.js` after a deploy — the kanji goal read
"34 / undefined". Shared assets are also referenced as `?v=YYYYMMDD`; with no-cache in
place a bump is only needed if a browser already holds a pre-no-cache copy.

**Changing the Caddyfile:** validate the new file in a throwaway container *before* it
replaces the bind-mounted one (a rejected reload keeps the old config running, but leaves
an invalid file that breaks the next restart):
`docker run --rm -e DOMAIN=yomie63.duckdns.org -v $PWD/Caddyfile.new:/etc/caddy/Caddyfile:ro caddy:2-alpine caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`,
then `cat Caddyfile.new > Caddyfile` (keeps the inode the bind mount points at) and
`docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile`.

---

## Architecture

```
POSTGRES (in-cluster, docker)
─────────────────────────────
known_kanji         character (PK), rtk_index, keyword, date_unlocked
kanji_data          rtk_index (PK), character, keyword, story, primitive_desc,
                    alternative_kanji, stroke_count
rtk_primitives      RTK primitives reference
primitive_introductions  passage-introduced primitives

passages            id (uuid PK), raw_text, tokens (jsonb), generated_at,
                    kanji_coverage (text[]), grammar_tags (jsonb), title,
                    sentence_breakdowns (jsonb), audio_url,
                    sentence_audio_urls (jsonb), arc_episode (int)

cards               id (PK), card_type ('vocab'|'kanji'), item_key,
                    due_at, stability, difficulty (pinned 5.0), elapsed_days,
                    scheduled_days, reps, lapses,
                    state ('new'|'learning'|'review'|'relearning'),
                    last_review, step, card_data (jsonb)
                    UNIQUE(card_type, item_key)

review_log          id, card_id (FK), reviewed_at, rating (1..4),
                    state_before, state_after, stability, difficulty,
                    scheduled_days

vocab_exposure      tracks word surface appearances across passages
daily_stats         per-day review/unlock counters
passage_days        date (PK, LOGICAL day — 4 AM rollover, America/New_York),
                    passage_id, episode_slug, words_added, completed_at,
                    override_used        ← the daily passage goal
added_words         (legacy — kept for migration; no longer the source of truth)


FASTAPI ENDPOINTS (api/main.py)
───────────────────────────────
Passages
  GET  /api/passages
  GET  /api/passages/{id}
  POST /api/generate
  GET  /api/generate/status
  GET  /api/arc/status

Kanji
  GET  /api/kanji                       known kanji map
  GET  /api/kanji/browse                paginated browser (with search, maturity)
  GET  /api/kanji/{char}/data           story, primitive_desc, mnemonics
  POST /api/kanji/unlock                manually unlock + create kanji card
  POST /api/kanji/lookup                kanji tapped while reading (recognition miss)
  GET  /api/kanji/lookups               open lookups → recognition quiz
  POST /api/kanji/lookups/clear         "Knew it" in the quiz

Vocab (in-app SRS)
  POST /api/vocab/add                   create vocab card from passage token
  GET  /api/vocab/added                 { item_key: card_id }  ← used to render Add/Remove state
  GET  /api/vocab/list                  full vocab browser data
  DELETE /api/vocab/delete/{card_id}
  POST /api/vocab/suspend               { card_id, mode: auto|never|always }
  GET  /api/kanji/tags                  rtk_index + keyword + known for all 2200

Review
  GET  /api/review/due                  next card to review
  POST /api/review/rate                 { card_id, rating: 1|3 }   ← 1=Missed, 3=Got it
  POST /api/review/bury                 push card to tomorrow, no algorithm impact
  POST /api/review/undo                 undo last rating
  GET  /api/review/forecast             { days: [...], optimistic: [...] }
  GET  /api/review/stats

Daily passage goal
  GET  /api/passage-goal/status         today's row + live count + streaks
  POST /api/passage-goal/override       low-yield escape hatch (2 per 7 days)

Goals + drills
  GET  /api/goals/today                 everything the goal dock shows, one call
  POST /api/drills/round                record a finished drill round → plan state
  GET  /api/drills/progress             30-day drill plan: targets, pass days, pace

TTS
  GET  /api/tts/word?text=<hiragana>    returns mp3 (cached by md5 of text)
  GET  /api/listen/tracks?ids=a,b       build intro+passage listening files → urls

Vocab housekeeping
  GET  /api/vocab/same-word             is this word collected under another spelling?
  POST /api/vocab/upgrade-kana          look up kanji spellings; upgrade kana cards

Stats
  GET  /api/stats/history               heatmap data
  GET  /api/stats/pulse                 right-now snapshot


FRONTEND (static/)
──────────────────
login.html      password gate
index.html      passage list + "Generate Ep. N" button
passage.html    reading view — the core experience
review.html    SRS review (2-button)
vocab.html      vocab browser with sort + maturity coloring
kanji.html      RTK browser, search, maturity tinting, stroke-order font
stats.html      heatmap + forecast
drills.html     mini-games: numbers, prices, counters, time, dates, colours
drills-data.js  drill content — hand-written reading tables, no server side
listen.html     play passages back to back (English intro, speed, repeat, lock screen)
sound.js        Sound.play — wakes a sleeping audio output before a cold clip
track.js        shared client-side instrumentation
goal.js         day boundary + goal bar rendering + KANJI_DAILY_GOAL
goal-dock.js    always-visible goal dock, bottom-left, on every page
audio/          passage TTS files: {passage_id}/full.mp3, s0.mp3, ...
audio/words/    per-word TTS cache, keyed by md5(reading)
fonts/          StrokeOrder.ttf for kanji.html
```

---

## Scene Scripts (the episode list)

Every episode is a **scene script**, not a journal entry: a transactional exchange
Shaya (シャヤ) has to get through. Speaker label, colon, line — one line per turn,
present tense, no narrator, no reflection. The old first-person past-tense travel
journal is gone; it structurally suppressed dialogue and pushed passages toward
atmosphere (always expressible) and away from transactions (fixed obligatory
vocabulary).

Each episode is a dict — `is_dialogue` no longer exists, every episode is dialogue:

```python
Episode = {
    "slug": str,
    "situation": str,            # one line, where and what
    "can_do": str,               # what Shaya must be able to accomplish
    "speakers": [                # order matters; first is always シャヤ
        {"name": str, "register": str}
    ],
    "pinned_staff_lines": [str], # reproduced verbatim in the passage
    "customer_functions": [str], # what シャヤ must accomplish, model picks wording
    "required_words": [str],     # obligatory to the scene — feeds the kana whitelist
    "target_turns": int,
    "register_mode": str,        # "service" (default) or "casual"
    "variation_count": int,      # distinct encounters of this scene (default 3)
}
```

`register_mode` gates the colloquial block (ね/よ/かな/じゃん, てる/ちゃう/とく/なきゃ).
Only `bar_smalltalk` is `casual` — service staff must not sound like friends.

26 episodes, sequenced against the real Oct 24 – Nov 7 itinerary
(Narita → Tokyo → Osaka → Takamatsu → Shodoshima → Okayama → Tokyo):

```
Arrival and transit   1 immigration      2 nex_ticket        3 platform_check
                      4 ic_card          5 hotel_checkin
Daily errands         6 konbini          7 drugstore
Eating                8 restaurant_entry 9 ordering         10 ramen_machine
                     11 izakaya         12 ingredients      13 paying
Shopping             14 secondhand_clothes 15 taxfree       16 stock_check
Longer transit       17 shinkansen      18 ferry_ticket     19 rental_car
                     20 gas_station
Events               21 livehouse       22 usj_staff
When it goes wrong   23 directions      24 wrong_order      25 room_key
                     26 bar_smalltalk   (casual register)
```

Default `target_turns` is 14 (12 for konbini/paying, 16 for izakaya/rental_car/
bar_smalltalk). Default speakers are シャヤ at です/ます plus the counterpart at 敬語
(`directions` uses 丁寧, `bar_smalltalk` uses タメ口).

## Kanji Constraint — The Load-Bearing Piece

Every word in every passage must have **all** of its kanji in `known_kanji`. Not "at least one" — ALL. `SOFT_VIOLATION_LIMIT = 0`.

**Three-phase generation:**

1. **Scout** — Claude lists ~40 safe words for the scene. Conservative: kana fallback if uncertain.
2. **Validate** — Python scans each word against `known_set`; drops anything with unknown kanji.
3. **Generate + repair loop** — Claude writes the passage. Python scans output:
   - Clean → done
   - Violations → surgical repair prompt naming exact word + unknown kanji + sentence
   - Still failing after 2 repair attempts → full regeneration (max 2 regens)
   - Total loop cap: `MAX_REPAIRS = 5`

**Repair framing:**
> "The word 電話 contains 話 which is not in the known kanji set. Rewrite this sentence to avoid using 話. Do NOT substitute kana (でんわ is not acceptable). Change what is being described so the same kanji restriction is satisfied naturally."

Scan implementation in `lib/kanji.py` — regex over CJK runs (`0x4E00–0x9FFF`).

### The kana whitelist — the one exception

The rule stays hard, but it gets a table. Some vocabulary is obligatory: you cannot
check in without 予約, or clear immigration without 滞在. When such a word contains an
out-of-set kanji the old prompt said "change the subject" — which is precisely why
passages drifted to atmosphere. Whitelisted words are written in **kana** instead.

**The whitelist is derived, never hand-maintained** (`build_kana_whitelist`):

1. Every `pinned_staff_lines` entry, `required_words` entry, and `customer_functions`
   gloss across all 26 episodes is segmented (longest-match against `SERVICE_LEXICON`,
   a reading dictionary — no morphological analyser is available in this project).
   A stem match only applies where okurigana actually follows, so 大きい's stem 大
   cannot swallow the 大 of 大変.
2. Any word with a kanji outside the approved set becomes an entry, storing both
   the kanji form and the kana form.
3. Unioned with `CORE_PHRASE_EXEMPT` — ~30 high-frequency service words exempt from
   both the kanji rule and the novelty penalty (repetition is the point).

`required_words` is what keeps scene-obligatory vocabulary out of the repair loop:
`hotel_checkin` needs 部屋 / 階 / 朝食, none of which appear in a pinned line, so
without it the model reaches for them and gets pushed to へや / 号室 / 朝ごはん.

Nothing else is ever whitelisted; an out-of-set word not on the table is rejected
exactly as before. Entries carry a `stem_kanji`/`stem_kana` pair so inflected forms
rewrite correctly (置いて → おいて, 温めます → あたためます).

Where it applies:

- **Phase 4** (scout validation) — a whitelisted word enters the pool in kana form.
- **Phase 6** (repair loop) — `apply_kana_whitelist` runs *before* the repair path and
  rewrites in place; only non-whitelisted out-of-set kanji count toward `MAX_REPAIRS`.
- **Phase 8** (annotation) — `mark_kana_forced` sets `base` to the **kanji** form and
  `kana_forced: true`, so the hover card can still show the real spelling. This is
  the only place the kanji appears. Matching is on the **exact dictionary form** and
  nothing else: a stem-prefix fallback claimed あの and ありがとうございます for 開く
  (stem あ), the particle の for 飲む (stem の), and あたたかい for 温める (stem あたた).
  The annotator already normalises `base`, so exact matching is sufficient.

Pinned lines are themselves kana-rewritten *before* going into the prompt, so
"reproduce verbatim" and the kanji rule can never contradict each other.

---

## Token Annotation Schema

Every token is annotated at generation time by Claude (Sonnet). Hover card is pure lookup — zero API calls at view time. Annotation happens in `scripts/generate.py → annotate_text()`.

```json
{
  "surface":       "落ち着いている",
  "base":          "落ち着く",
  "reading":       "おちついている",
  "base_reading":  "おちつく",
  "pos":           "verb",
  "definition":    "to settle down, to calm down",
  "base_definition": "to settle down (dict. form)",
  "pitch_accent":  0,
  "concept_tag":   "te-iru-resultant",
  "grammar_note":  "ている as RESULTANT STATE — the settling completed, the calm is what remains.",
  "steps": [
    { "from": "落ち着く", "to": "落ち着いて",     "rule": "u-verb te-form",
      "detail": "て puts 落ち着く into its conjunctive state — suspended, incomplete." },
    { "from": "落ち着いて", "to": "落ち着いている", "rule": "て + いる (resultant state)",
      "detail": "いる attaches to the suspended て-form. For a change-of-state verb, ている = the change completed and the result persists." }
  ]
}
```

**Speaker labels are never tokens.** The annotator sometimes tokenized a label (店員 /
シャヤ), which rendered inside the sentence (店員いらっしゃいませ) and leaked into the
breakdown. `drop_label_tokens` runs after annotation and removes any token lying on a label
span — but a line that OPENS with the label's own text (「シャヤ：シャヤです。」) keeps its
dialogue word unless the annotator emitted it twice. Old passages: `scripts/fix_label_tokens.py`.

**Honorific お/ご is not part of a noun's base form.** ご利用 → base 利用, お時間 → 時間;
the surface keeps the prefix. The annotator did this only sometimes, so it's a rule:
`lib/kanji.strip_honorific` (with `HONORIFIC_KEEP` for lexicalised words — お茶, お金,
お願い, ご飯… — and verb patterns like お持ちする / お願いします left alone). Applied after
annotation (`strip_honorific_tokens`), in `/api/vocab/add`, and backfilled by
`scripts/fix_honorific_bases.py` (old key kept as `card_data.honorific_key`).
The same hook maps `BASE_HEADWORD` (lib/kanji): みたいだ → みたい, ように → ようだ (one
card, both senses) — the annotator emitted both spellings and they became separate cards.

**Tokenization rules — enforced in the annotation prompt:**
- Quote characters 「 」 『 』 must always be standalone tokens — never merged with the words they surround.
- Other punctuation (。、!?…—) likewise gets its own token.
- Each verb/adverb/noun is its own token, even inside dialogue.

**Steps rules — each step must answer:** (1) what is this form structurally, (2) why is it allowed to attach here, (3) what does it contribute (meaning/property).

**Grammar framing — always Cure Dolly style:**
- が marks the *true grammatical subject*, always.
- は is a *topic marker* — sits outside the SOV engine.
- Zero pronoun ∅が is a real grammatical element; name it explicitly.
- ている has two readings — always disambiguate (ongoing action vs resultant state).
- を has two roles — always disambiguate (object vs path traversal).
- ていく = action moving away from now. てくる = action arriving toward now.
- たい is a *feeling adjective* grammatically, not just "want to."

---

## Word Card (Hover Card) Spec

Tap any word → right sidebar on desktop (≥700px), bottom sheet on mobile. The word open
in the sidebar is boxed (`.token.active`, re-applied on re-render); an open breakdown
highlights its sentence (`.sentence.breakdown-active`). Clicking anywhere on the page
closes it — except a word, the card, a button/link, or the end of a text selection (the
desktop overlay is click-through, so a document listener does this).

Layout (top to bottom):
1. × close
2. Surface (large) + reading + POS + ▶ pronounce (calls `/api/tts/word?text=<reading>`, NOT the kanji surface — otherwise 外 reads as "gai" instead of "soto")
3. RTK kanji tags — one per kanji: `[字 #419 Wither]`. Tapping one shows that kanji's
   review-card back (kanji + stroke order, your primitives, story, "as a primitive",
   next review). **One implementation, `static/kanji-card.js`** (`KanjiCard`): in the
   passage sidebar it swaps the word card (`showKanji`, `← word` / Escape to return);
   on review.html and vocab.html the tags (`KanjiCard.tag`) open it as a pop-up that
   swallows keys while open, so space/F can't rate the card underneath. A kanji still queued in the recovery backlog offers **Review it today**
   (`POST /api/recovery/pull`) — released on top of today's share.
4. Definition
5. Base form — shown as `← 落ち着く` if surface differs
6. Pitch accent — `Pitch: ⓪ — flat (heiban)`
7. Conjugation steps
8. Grammar note
9. **Vocab add/remove block** (`#anki-actions` div, rendered by `renderAnkiActions(tok)`):
   - If not in deck: primary button `+ Add <base> (<reading>) — base form` + secondary link `or add as <surface> instead` if surface ≠ base
   - If in deck: `Remove <base> (<reading>)` button (with confirm)
   - State map: `addedWords = { item_key: card_id }`, synced via `GET /api/vocab/added` on page load + on `visibilitychange`

Sentence breakdown (≡ at end of each sentence): replaces card content with pre-generated Cure Dolly breakdown (STRUCTURE / HOW IT WORKS / PLAIN ENGLISH).

Card back text is selectable — `.flip-back, .flip-back * { user-select: text }` overrides the wrap-level `user-select: none`.

---

## SRS — Pure SM-2 (Anki defaults)

`lib/fsrs.py` (name kept for historical reasons; algorithm is SM-2, NOT FSRS).

```python
LEARNING_STEPS_SEC = [60, 600]     # 1m, 10m
RELEARNING_STEP_SEC = 600          # 10m
GRADUATING_INTERVAL_D = 1          # interval after passing learning steps
GOOD_MULTIPLIER = 2.5              # interval × 2.5 on Got it (rating 3)
MIN_INTERVAL_D = 1
MAX_INTERVAL_D = 365 * 50
FIXED_DIFFICULTY = 5.0             # pinned — no drift, no normalization
```

**Rating system: 2 buttons only.**
- `1` = Missed → reset to learning (or relearning if in `review` state) with 10m step
- `3` = Got it → advance through learning steps; from `review`, interval × 2.5 with ±5–15% Anki-style fuzz

**Card state machine:** `new → learning → review → relearning → review`. `step` field tracks position in `LEARNING_STEPS_SEC` while in learning/relearning.

**Fuzz:** Anki-style, applied to scheduled days. ±5% for intervals ≥1mo, ±10% for ≥1w, ±15% for shorter. Seeded by card_id + reps for determinism per rep.

**Pinned difficulty=5.0** is deliberate. Difficulty drift caused silent corruption in past iterations — see [historical] May 24 SRS overhaul. Don't reintroduce it without a very good reason.

**Review UI (`review.html`):**
- 2 rating buttons: Missed / Got it
- Persistent `card-actions` row visible before flipping: **Undo** + **Bury** (push to tomorrow, no algorithm impact)
- Auto-play pronunciation uses `card_data.base_reading || card_data.reading || item_key`
- Pronounce button passes the reading (hiragana) to `/api/tts/word`

---

## Suspension — vocab waits for its kanji

A vocab card whose word contains a kanji that isn't unlocked yet is **suspended** in the
Anki sense: it never comes up for review, its scheduling is untouched, and it starts
appearing the moment the last missing kanji is unlocked.

**Suspension is DERIVED, never stored** — `ACTIVE_SQL` in `api/main.py` is the single
definition, used by `/api/review/due`, `/api/review/forecast` and `/api/review/stats`.
Unlocking a kanji therefore needs no backfill and the two can never drift apart.
`/api/kanji/unlock` reports `unsuspended: N` so the UI can say what woke up.

`card_data.suspend_mode` overrides the rule: `'never'` = study it anyway (a word read in
kana), `'always'` = suspended by hand. Absent = follow the kanji. `POST /api/vocab/suspend
{card_id, mode}` sets it; the vocab browser exposes it as **Study anyway** / **Suspend**.

- **Both mode comparisons in SQL must be null-safe.** `card_data->>'suspend_mode' = 'never'`
  is NULL when the key is absent, which makes the whole expression NULL — that reads as
  "not active" in a WHERE but ALSO as "not inactive" in a COUNT, so suspended cards
  vanished from the tally while filtering still looked right. Use `IS NOT DISTINCT FROM`.
- Due counts exclude suspended cards; `kanji_total` / `vocab_total` still count everything.

**Kanji tags are computed, never trusted from the client.** `_kanji_info()` returns
`{character, rtk_index, keyword, known}` for every kanji in the word, and
`/api/kanji/tags` serves the same for all 2200. `passage.html` could only ever see the
*known* kanji, so the `kanji_entries` it sent silently omitted the rest — which is why
words with locked kanji showed no RTK tags. `/api/vocab/list` and `/api/review/due` now
return a fresh `kanji` array; `cd.kanji_entries` is the legacy stored copy and only a
fallback. The passage word card tags the union of surface + base kanji, so a kana-forced
word (まちじかん) still shows 待 #944 / 時 #171 / 間 #1747 · locked.

## Vocab Browser (`vocab.html`)

- Sort dropdown:
  - Recent first (default) — `ORDER BY id DESC`
  - Oldest first — `ORDER BY id ASC`
  - By passage (chronological) — group by `passage_id`, then `sentence_idx`, then `id`
- Search box (filters surface/reading/definition).
- Maturity coloring (stability bands).
- Pronounce button uses the stored reading.
- Delete button → `DELETE /api/vocab/delete/{id}`.

Duplicate prevention is enforced at two layers: DB `UNIQUE(card_type, item_key)` + `ON CONFLICT DO NOTHING` in `/api/vocab/add`, plus the frontend `addedWords` map check before issuing the call.

**Kana cards grow into kanji.** A word stored in kana because its kanji weren't known
(わたす) becomes 渡す as soon as every kanji is unlocked — same card id, scheduling and
history; only `item_key` changes (`card_data.kana_key` keeps the old one). The kanji
spelling comes from a one-time lookup per kana card (`card_data.kanji_form`, null = normally
written in kana), in two passes: a proposal, then a yes/no check per spelling ("do NHK and
newspapers normally write it this way?") — one pass alone proposed 点く for a light coming
on, 畏まる, 如何, 貰う, 側 for そば. Upgrades run on every unlock (reported as `upgraded`),
after each add (background thread), and via `POST /api/vocab/upgrade-kana`. A clash with an
existing kanji card merges (`_merge_vocab`).

**One word, one card — across spellings.** UNIQUE can't see わたす and 渡す as the same
word (different keys); both reached the deck (also 窓/まど, 致す/いたす — merged, history
re-pointed, meanings combined). `_same_word_card` is the one definition: same reading, one
spelling is the bare kana reading, AND the meanings share a content word. Reading alone is
not enough — 着く "to arrive" / つく "to turn on" (点く) are different words and both stay.
The passage card asks `GET /api/vocab/same-word` before offering + Add and shows
"✓ Already collected as わたす"; `/api/vocab/add` refuses with 409 `same_word` unless
`allow_homophone` (the "different word that sounds the same?" link). Suspended cards count
as collected, and the card says so ("suspended until you unlock 食").

---

## Kanji Browser (`kanji.html`)

- Paginated grid of known + locked kanji.
- Sticky header with daily-goal banner.
- Search: kanji / keyword / story text / RTK index / primitive.
- Maturity coloring driven by SRS stability of the corresponding kanji card.
- Stroke-order rendering via `StrokeOrder.ttf` (a font with strokes encoded as glyphs).
- Keyboard shortcuts: `s` / `d` / `f` for quick actions.

---

## TTS Spec

- Voice: `ja-JP-Neural2-C` (B as fallback), speaking rate 0.95.
- Passage audio generated at creation: full passage + per-sentence segments → `static/audio/{passage_id}/full.mp3`, `s0.mp3`, ...
- **Passage/sentence audio is synthesized from the annotated token READINGS, not the kanji surface.** `generate_passage_audio(..., tokens=...)` reconstructs each sentence via `spoken_sentences_from_tokens` — raw_text with every token surface swapped for its `reading`. This makes the **annotation the single source of truth**: the spoken audio can never diverge from the reading shown on the hover card. Synthesizing from kanji surface let Google's engine guess homograph readings (方 → ほう/かた, 白んでいく → しらんで/しろんで) that disagreed with the card. **Always pass `tokens`.** Corollary: a wrong reading in the audio now means a wrong `reading` in the token — fix the token (`scripts/fix_token_reading.py`) then re-run `scripts/regen_audio.py <id>`.
- Reconstruction preserves sentence count: readings never contain 。！？, so `split_sentences` yields the exact same segmentation as the surface — keeping alignment with `sentence_speakers` and the per-sentence audio urls across all token eras (standalone-punct / appended-punct / stripped-punct old passages).
- `scripts/regen_audio.py [<id>… | --all]` rebuilds audio for existing passages from their stored tokens (used to repair old surface-driven clips).
- **Cache-busting:** stored `audio_url` / `sentence_audio_urls` carry a `?v=<md5-8-of-bytes>` suffix. Passage audio is rewritten in place at a stable path (`s3.mp3`), so without the version query a browser/proxy replays the old mp3 even after regeneration — you'd hear the *old* reading and think the fix didn't take. The `?v=` changes only when the audio bytes change, forcing a refetch. StaticFiles ignores the query string when resolving the file. After any regen, a normal page reload is enough — no hard refresh needed.
- Per-word audio: `/api/tts/word?text=<hiragana>` → cached at `static/audio/words/{md5(text)}.mp3`. **Always pass the reading, not the kanji**, otherwise on-yomi will be used (e.g. 外 → "gai" instead of "soto").
- **Speaker labels are never spoken.** Scripts render as `シャヤ: …`, but
  `spoken_sentences_from_tokens` computes the label spans (`speaker_label_spans`) and
  drops both the label tokens and the label characters in the gaps. Labels contain no
  。！？, so the sentence count is unchanged and the per-sentence audio urls stay
  aligned with `sentence_speakers`. The one-line stage direction at the top of a
  script IS spoken — it is content, not a label.
- Slow toggle on passage page: `audio.playbackRate = 0.7`.
- **Speaker attribution in journal-era passages was a model guess and got it wrong**
  (Ep. 7: 8 of 15 sentences, staff lines in Shaya's voice and vice versa; Ep. 4: 2).
  Fixed by hand and re-rendered. Script-era passages derive speakers from the labels
  (`speakers_from_labels`) and cannot drift. When correcting one: set
  `sentence_speakers`, then `scripts/regen_audio.py <id>` to re-voice the clips.
- **The full-passage track is the per-sentence clips joined** (`join_clips`, 650 ms
  `silence_mp3` between turns) — never one TTS request. It used to be synthesized as one
  block in the narrator's voice, so scripts played every speaker as シャヤ. Clips are raw
  MPEG-2 L3 frames (no ID3/Xing header), so byte concatenation is a valid stream; the
  English intro voice has the identical format. Existing passages:
  `scripts/rebuild_full_audio.py --all` (no re-synthesis).
- **All playback goes through `Sound.play(audio)` (`static/sound.js`).** Outputs (Bluetooth
  especially) sleep after silence and lose ~1 s on wake — a cold clip's start was cut off.
  Cold: an inaudible −80 dBFS hum wakes the output and the clip starts 600 ms later.
  Warm: the hum runs 30 s past the last clip, so consecutive plays start instantly.
- **Listening page (`listen.html`).** `GET /api/listen/tracks?ids=` writes one file per
  passage — English intro (`synthesize_english`, en-US-Neural2-F; "Episode 11: Izakaya."
  + the scene line when the passage really is that scene) + 900 ms + full.mp3 — to
  `audio/<id>/listen.mp3`, served by StaticFiles (Range support — iOS won't stream
  without it). One file per passage, one `<audio>` element reused, tracks fetched ahead,
  Media Session handlers: keeps playing with the phone locked. Speed, repeat-each,
  loop/stop, intro on/off; selection remembered in localStorage.

---

## Pitch Accent (`lib/pitch.py`)

**Pitch comes from a dictionary + accent rules (OpenJTalk, `pyopenjtalk-plus`), never
from a model.** The old values were Claude's guesses; checked against the dictionary,
43% of single-word vocab cards were wrong (歩く 0 → 2, 座る 3 → 0, 遠い 3 → 0, 光 0 → 3).

- `word_accent(word, reading)` — accent type of any form, or None when the dictionary
  can't vouch (reading disagrees, bare particle, several accent phrases). Used by
  `/api/vocab/add` and `add_meaning` via `_card_pitch`; `_fill_pitch` (model) is the
  last resort. Cards and tokens carry `pitch_source: 'dict' | 'model'`; the word card
  labels a model value "estimate".
- `sentence_pitch(tokens)` — accent phrases with a high/low per mora, mapped to token
  indices. Stored per passage as `passages.sentence_pitch` (aligned with breakdowns).
  OpenJTalk's segmentation is aligned with ours at shared cut points; where its reading
  of a stretch disagrees with the annotation, **our reading wins** and the phrase is
  marked uncertain (dashed). は/へ as particles = ワ/エ is not a disagreement.
- **Kana words need a kanji spelling for the lookup** — the dictionary is keyed by
  kanji, so まど comes out as ま + ど and さようで chains onto the previous phrase.
  `add_accent_spellings` asks Claude (one call per passage) for the kanji spelling of
  kana content words, in context, and keeps only spellings OpenJTalk reads back as our
  reading. Stored as `token.accent_spelling`; never displayed.
- Generation runs `apply_pitch` after annotation; `scripts/fix_pitch.py [--dry-run]`
  backfills passages and vocab (backup taken first: `backups/pre_pitch_*.sql`).
- Display: **Pitch** toggle on the passage page — ON by default (it was off, and went
  unnoticed), remembered; one SVG per accent phrase (dot per mora, high/low rows),
  under each sentence and always at the top of a sentence breakdown. Tapping a mora
  opens its word.
- It is the STANDARD Tokyo accent. The TTS voice picks its own pitch and can differ;
  checking the audio's pitch against the line is a possible next step, not built.

## Generation Pipeline (`scripts/generate.py`)

```
GENERATE_MODEL  = "claude-opus-4-7"      # write + repair
ANNOTATE_MODEL  = "claude-sonnet-4-5"    # token annotation + breakdowns
MAX_REPAIRS = 8
SOFT_VIOLATION_LIMIT = 0
```

**CLI:**
```
python scripts/generate.py              # next arc episode
python scripts/generate.py --episode N  # specific (0-indexed)
python scripts/generate.py --dry-run    # print without saving
```

**Or via the web UI:** "Generate Ep. N" button on `/` → `POST /api/generate` (runs in thread pool, ~60s).

**Full pipeline:**
1. Load known kanji set + recent grammar tags from DB
2. Determine next arc episode
3. Load last 3 passages for continuity
4. Scout vocab (Sonnet) → validate (Python, kana-whitelist aware)
5. Write the **script** (Opus — pinned lines, customer functions, per-speaker register)
6. Repair loop: kana-whitelist rewrite first (free), then repair, then regenerate,
   then kana fallback
7. Proofread (Opus) — grammar AND script requirements: pinned lines verbatim, every
   customer function attempted, turn count met, register not flattened. Failures go
   back through repair. Then generate title (`"Ep. N — Slug Title"`)
8. Annotate all tokens (Sonnet) — see Token Annotation Schema for required fields and
   tokenization rules — then `mark_kana_forced` restores kanji dictionary forms
9. Generate per-sentence breakdowns (Sonnet)
10. Save to DB
11. Generate TTS (full + per-sentence)
12. Update DB with audio URLs

---

## Spoken-Language Features

A clean script isn't speech. `SPOKEN_FEATURES_BLOCK` goes into the phase 5 prompt
before the kanji rule and sets per-passage **minimums**, which phase 7 verifies:

| Feature | Min | Examples |
|---|---|---|
| Backchannels (相槌) | 4 | はい / ええ / そうですね / なるほど / うん / へえ |
| Fillers (フィラー), mostly シャヤ | 3 | えっと / あの / まあ / なんか / ちょっと |
| Trailing setups (言いさし) | 1 | 〜んですけど… / 〜んですが… / ちょっと… |
| Echo confirmation | 2 | 「二名様ですね」→「はい、二名です」 |
| Self-repair | 1 | あ、じゃなくて… / えっと、違います |
| Non-fluent strategies from シャヤ | 2 | もう一度お願いします / 〜ということですか / わかりません |

**The counting is done in Python, not by the model** (`spoken_feature_report` /
`spoken_feature_shortfalls`). Opus is unreliable at counting its own output — it
reported minimums as met when three of them were at zero. Shortfalls go to
`repair_spoken_features`, a targeted call naming exactly which feature is short and
by how much.

`repair_spoken_features` is a GENERATION call, so it carries the approved kanji list
— unlike the proofreader, which must never see it. Without that, every repair
introduced a fresh unknown kanji and was discarded, leaving the shortfall in place.
If one still slips through, the candidate goes to `repair_text` once before being
abandoned; a repair that drops a pinned line is discarded outright.

**`repair_text` must be given the pinned lines.** Left to itself it rewrites whole
sentences and quietly drops one, which then invalidates the repair it was called to
rescue — the spoken-feature fix failed this way: the repair introduced 冷, the kanji
follow-up removed it correctly and dropped 「以上でよろしいですか」 in the process, and
the whole candidate was discarded. Every call site passes `pinned_lines_for(ep, whitelist)`.

**Every Japanese example in a prompt must itself satisfy the kanji rule.**
`audit_prompt_examples` enforces this at generation time and warns loudly if not.
The trailing-setup hint used to read 「ちょっとお伺いしたいんですが…」; the model copied
it faithfully, 伺 is out of set, the repair was rejected every single time, and the
shortfall it existed to fix was therefore never fixed. Concept labels in the English
instructions (相槌, 尊敬語, 謙譲語) are exempt — they name ideas and are never written
into a script. `食べている` in the grammar pool was the same hazard (食 is out of set).

The block also fixes honorific direction: staff use 尊敬語 for the CUSTOMER's actions
(お決まりですか) and 謙譲語 for their own (お持ちします). Never reversed.

**ね is not prohibited and must not be.** It attaches to any predicate and inherits
its politeness (帰るね / 帰りますね / お帰りになりますね); ね on a 敬語 predicate
(カードでございますね) is correct service speech. It is in `GRAMMAR_POOL` as
`ne-confirmation`, alongside `yo-assertion` and `kke`, and the annotation prompt
requires a grammar note for every sentence-final particle.

**The proofreader does not judge kanji.** It cannot see the approved set, so it has
no basis for the call, and its guesses were wrong — it kana-ified 大丈夫 because it
believed 丈 was out of set (丈 is RTK #1). Phase 7 is grammar, completeness,
pinned-line fidelity, turn count, register, honorific direction, and the spoken
minimums. Kanji belongs to the Python validator in phases 4 and 6, and run()
re-validates after proofreading.

---

## Vocabulary Novelty

New words per passage fell from ~50 (Ep. 2) to 19 (Ep. 11), with a third of a passage
repeating the one before it. Two causes, both fixed:

**1. Novelty was only a request.** The prompt listed recent words and said "avoid
reusing content words" — nothing counted the result, the same mistake the spoken-feature
minimums used to make. Now Python counts it: `extract_lemmas` (a small, fast Sonnet call)
against `load_seen_lemmas` (every content word in every passage), and `repair_novelty`
asks for the shortfall by name, up to 2 repairs. A repaired draft is re-validated —
kanji, pinned lines, line structure — before it is accepted, and speakers are recomputed.

- **The gate runs BEFORE annotation.** Annotating a 39-line script takes ~6 minutes;
  re-annotating per repair pushed a generation past 20. Annotation happens once, after.
- **Targets are in `extract_lemmas` units (~70% of the annotated count**, measured over
  Eps. 9–11): `NOVELTY_TARGET` 18 ≈ 26 annotated new words; 8 for a variation, which is
  supposed to reuse its scene's vocabulary. The annotated count is logged after.
- **The repair reaches for out-of-set kanji** unprompted (生ビール, 海藻サラダ, 焼きたて,
  煮物, 鮮魚 — 生 is RTK #1555, one past where he is). It gets the fresh half of the
  scout pool and an explicit warning; leftovers go through `repair_text` rather than
  discarding the passage, so the other new words survive.

**2. Scenes of a kind sat together.** The episode list follows the itinerary, so 8–13 are
all eating. `EPISODE_DOMAIN` tags each scene (transit / stay / errands / eating /
shopping / events / trouble / social) and `pick_next_episode` prefers an unseen episode
whose domain differs from the last two passages — after four eating scenes it served
shopping, not Ep. 12.

The scout also gets the seen-word list, must return ≥35 unseen entries out of ~60, and
half must be scene-specific (objects, product words, sizes, materials) — a list of
greetings and generic service verbs is a failed list. Latin-letter entries are dropped
("Here" leaked into a pool).

## Who speaks, and whole scripts

Two Python gates, added after Ep. 12 shipped with `シャヤ：ご試着なさいますか` (honorific
aimed at a customer, in the customer's own mouth) and a final line cut off at
`店員：似た柄。`.

**Truncation.** Every call returning a whole script goes through `script_message`, which
raises on `stop_reason == "max_tokens"` — only the annotator checked this before, so a
rewrite that ran out of tokens was used as-is and `terminate_lines` put a 。 on the stump.
Script calls now get 8000 tokens (the repairs had 2048 — a 30-line rewrite does not fit).
`looks_truncated` is the backstop for a model that stops on its own: last line
unterminated AND under 5 characters of content. Deliberately narrow — pinned lines
legitimately arrive without 。 (何名様ですか) and a line may end 「…」.

**Speaker roles.** `role_violations` flags staff-only language in シャヤ's lines —
いらっしゃいませ, かしこまりました, 少々お待ちください, でございます, ご〜なさいますか,
お〜ですか (ありがとうございます and friends exempted). `repair_roles` either moves the
line to the staff member or rewrites it as the customer's version. The proofreader is
asked about honorific direction and still let this through: model checks drift.

Both run before annotation, and every candidate is re-validated (kanji, pinned lines,
line structure, truncation) before it replaces the text. Repairing a saved passage by
hand: fix raw_text, re-annotate, regenerate only changed breakdowns, `regen_audio.py`,
then re-point mined cards — they store the sentence WITHOUT its speaker label, and
`sentence_idx` shifts when a line splits.

## Old passages catch up with new kanji

A passage keeps the kana it was written with (わたして, まど, ていしょく) long after the
kanji are known. `lib/kana_upgrade.upgrade_passages` rewrites those tokens once every kanji
of the word's usual spelling is known — surface, base, raw_text, breakdowns, and the
sentences stored on cards mined from the passage (readings unchanged, so audio and pitch
stay valid; `token.kana_upgraded_from` keeps the old surface). It runs after every
generation and via `scripts/upgrade_passage_kana.py [--dry-run]`.

Spelling: `kana_forced` tokens already carry it in `base`; other kana words are asked once
with the same two-pass NHK check the kana vocab cards use (`lookup_kanji_forms`, moved to
lib/kana_upgrade) and cached in `kana_spellings` (kana, meaning) — null = stays kana
(さよう, いたす, ください). Only words whose `accent_spelling` is fully known are asked.
Fix a wrong answer in the table (はじめ "at first" → 初め, not 始め).

Merged cards (わたす + 渡す) mark the absorbed meanings `same_sense: true`; review shows
them as "Also seen in" sentences, not as a second numbered meaning.

## Variations

Hearing an interaction once isn't enough, so each scene has `variation_count` (3)
distinct encounters. All takes of a slug **share** `can_do`, `pinned_staff_lines`,
`required_words`, `speakers`, `register_mode`. They **differ** in the complication,
シャヤ's wording, the counterpart's manner, and which non-fluent strategies he uses.

```
A — standard                 the canonical run, nothing goes wrong
B — complication             out of stock / reservation missing / unexpected
                             question / price differs / card declined
C — comprehension breakdown  counterpart speaks fast or uses an unfamiliar phrase;
                             シャヤ must ask for repetition or confirm back
```

Take N gets profile `"ABC"[N % 3]`. Stored on `passages.variation_profile`; titles
read `Ep. 13 — Hotel Checkin (take B)`. Previous takes of the same slug go into the prompt,
and **シャヤ's own substantive lines are listed explicitly as forbidden** — a general
"avoid this wording" over a wall of script was not enough, his opening line came back
identical in all three takes. Short backchannels and fixed service formulas are
expected to repeat; they are formulas.

**Novelty penalty is exempt within a variation set.** Variations are supposed to
share vocabulary; that repetition is the entire point. Any surface already used in
an earlier take of the same scene is struck from the novelty list.

**Scheduling** (`pick_next_episode`), in order:

1. Prefer an unseen episode — a scene never read beats a re-run.
2. Variations unlock only once `MIN_SEEN_BEFORE_VARIATIONS` (8) episodes are seen.
3. Interleave settings — among due variations, one in a different domain from the last
   passage comes first. (It used to be "never two variations in a row", which blocked
   generation for good once every scene was seen: only variations are left by then.)
4. A variation is eligible only if its episode's newest take was **read** at least
   `VARIATION_SPACING_DAYS` (5) ago and the episode has takes left.

Read date comes from `passage_days.completed_at`, falling back to `generated_at` —
the spacing rule is about reading, not generating. When nothing is due,
`/api/arc/status` returns `available: false` with a `reason`, and the generate
button says so instead of offering a call that would 409. The spacing is a feature.

---

**Passages are numbered by READING order, not arc position** (`next_passage_number`:
count of passages + 1). The scheduler interleaves settings, so arc order skips around —
izakaya (arc 11) then shopping (arc 14) — and a title jumping 11 → 14 just looks broken.
`/api/arc/status` returns `display_number` for the generate button. The listening page's
English intro parses both title shapes.

## Daily Passage Goal

A **running goal**, counted like kanji unlocked today: words added today from ANY passage
(`_words_added_today` — vocab cards with a `passage_id` whose first meaning's `added_at`
falls in today's logical day). Reaching the gate (`MIN_WORDS` = 8) completes the day **by
itself** — there is no "Done adding words" button and no `/complete` endpoint. If no
passage is active today, the completed row points at the passage most of today's words
came from, so the streak still has a day. Live count, so deleting a word decrements it
(a day already completed stays completed). The passage view's footer shows `Words today
6 / 8` on every passage.

**Variations move the gate, not the rule.** A re-run of a scene already read is
expected to be low-yield, so profiles B and C complete at `MIN_WORDS_VARIATION = 4`
instead of 8. Profile A and any first read still need 8. The passage view shows which
profile it is, so the lower gate never looks arbitrary.

**Low-yield override** — for a passage that genuinely has fewer than the gate's worth
of unknown words.
Completes the day, preserves the streak, logs `override_used: true`. Capped at 2 per
rolling 7 days; past that the button is refused with a 409 and the real count is required.
An override used on a **variation does not count against the cap** — a re-run being
low-yield is expected, not an excuse, so it must not consume the budget that exists to
stop first reads being skipped.

**An unfinished passage follows you into the next day** (`_carry_over_active`, run by
`_goal_state` and by `/api/generate`). If today has no row, the most recent day's row
moves to today — but only if it's incomplete; a finished day is history and stays put.
Without this, a passage generated Tuesday and read Thursday had no Thursday row: the goal
said "none yet", the words added from it counted for nothing, and it couldn't be marked
done (Ep. 9: 15 words added, dock showed "none yet").

**One active passage at a time.** Generating while today's is incomplete prompts for
confirmation and *replaces* it (same arc episode, row repointed) rather than queueing.
The replaced passage stays readable in the list — passages are never deleted — but it
is no longer the active one.

**Starting the day early:** between midnight and 4 AM, `POST /api/day/start-early` (dock
button, review done screen) begins the new logical day NOW — its recovery share releases
and reviews count toward it. The day being left is banked in `recovery_days` if its share is
≥95% cleared (leftovers carry into the new day and would otherwise cost it). An
`early_starts` row may also start a day LATE (started_at after 4 AM) — that extends the
previous day; `logical_date` handles both. No UI for extending yet; insert the row by hand.
The server-side day boundary lives ONLY in SQL functions
created at startup — `day_start(d)`, `logical_date(ts)`, `logical_today()`, reading
`early_starts` — and `_logical_today()` calls them; never hand-write `- INTERVAL '4 hours'`
again.

Day boundary is the kanji tracker's: local date with a **4 AM rollover**. The definition
lives once, in `static/goal.js` (`Goal.logicalDateOf`) on the client and `_logical_today()`
on the server; `kanji.html` was refactored onto the shared widget, unchanged in behavior.

---

## Grammar Biasing

Each passage records `grammar_tags: { concept_tag: count }`, e.g. `{"te-iru-resultant": 2, "te-iku": 1}`. The last 10 passages are aggregated. Generation prompt biases toward tags seen <3 times recently. Naturalness wins over grammar coverage.

Grammar pool: `te-iru-ongoing`, `te-iru-resultant`, `te-iku`, `te-kuru`, `nagara`, `tai`, `temo`, `tara`, `node`, `ba`.

---

## Drills (`drills.html`)

Bulk vocabulary that scene scripts can't carry: numbers, prices, counters, time, dates,
colours. Pure client side. Each category has see→pick, hear→pick, hear→type (numeric sets),
and a match board, plus a tap-to-hear reference table. Rounds are 15; a miss is re-queued
once. Best scores and settings live in localStorage.

- **Irregular readings are hand-written tables** (`COUNTERS[].r`, `HOURS`, `DAYS`, …), never
  derived from sound-change rules. Only plain numbers are built, from hand-written
  hundreds/thousands tables.
- **`accept` lists every valid reading** (しちにん beside ななにん, はちふん beside はっぷん) so
  a correct alternative is never shown as a wrong option. Traps are the wrong sound
  change (さんほん, いちふん), filtered against `accept`.
- Audio is `/api/tts/word` with kana only — **sent as katakana**. Hiragana は is ambiguous
  (ha / particle wa) and a synthetic number string isn't a dictionary word, so the engine
  guessed the split: 248円 came out "yonjuu WA chi en". Katakana ハ is only ever "ha".
  Vocab audio stays hiragana — real words are dictionary entries (ごはん reads fine).
  Kanji are shown only if every one is known.
- **Numbers/prices show every form.** Long readings are displayed chunked at each unit
  (`chunk`: さんまん・よんせん・はっぴゃく) — display only; audio, answer checks and traps
  use the unbroken reading. A revealed answer shows digits · kanji · reading together
  (64,635 · 六万四千六百三十五 · ろくまん・…). **Read the kanji** mode (`kind: 'kanji'`)
  shows 三千八百 and asks for the number; 円 follows the known-kanji rule (えん until
  unlocked). Hiragana stays in *Read it* on purpose: only kana can show the sound
  changes (三百 looks regular; さんびゃく vs さんひゃく is the test).

**Drill goal + 30-day plan** (server-owned, `drill_rounds` table). Every finished round
is POSTed to `/api/drills/round`. Daily goal: `DRILL_DAILY_ROUNDS` (2) rounds of anything.
Plan: every entry in `DRILL_TARGETS` (8 category/range pairs — dates needs three) must be
**comfortable** within `DRILL_PLAN_DAYS` (30): a LISTENING round (`hear` / `hear-type`) at
`DRILL_PASS_SCORE`+ (13/15) on `DRILL_PASS_DAYS` (2) different logical days. Listening
because that's what the counter demands; two days because one good round can be
short-term memory. The plan clock starts at the first recorded round — no hand-set date.
Test plan logic inside a rolled-back transaction, never with real POSTs: a test round
would start the clock and count toward today.

## Goal dock (`goal-dock.js`)

The main goal display — the passage-list card and the passage footer were removed as
redundant. Exception: the kanji browser has its own **Kanji today** bar (`refreshKanjiGoal`,
recovery's new_kanji_per_day or `Goal.KANJI_DAILY_GOAL`, plus the RTK countdown), because
that page is where kanji get unlocked. The passage page keeps just what's specific to it: the A/B/C
profile chip under the title and the Low-yield button beside Furigana/Slow.
Today's goals, fixed bottom-left on every page: kanji unlocked / `Goal.KANJI_DAILY_GOAL`,
passage words / gate, reviews done vs still due, drill rounds / 2, plus plan pace and
passage streak. One call: `GET /api/goals/today`. Expanded card at ≥1200px, compact pill
below (the card would cover content); the toggle is remembered in localStorage. Refreshes
on load, focus, every 60s, and via `GoalDock.refresh()` / `refreshSoon()` — called after
an unlock (kanji.html), an add/remove (passage.html `refreshGoal`), a rating (review.html,
debounced), and a drill round. Lifts itself above `#goal-footer` on the passage page.
The kanji target is defined ONCE in `goal.js`; the kanji page banner reads it too.

## Recovery mode (started Nov 11, 2026)

After a break (Sep 22 – Nov 11: no reviews through the Oct 24 – Nov 7 trip) 1,232
cards were overdue, passing ~30%. That is relearning, not a review session, and a
four-figure due count is a reason not to open the page. Recovery mode holds the
backlog and hands it out a share per day.

- `recovery` (one row: active, kanji_per_day 40, vocab_per_day 10, new_kanji_per_day 0),
  `recovery_backlog` (card_id, ord, orig_due_at, reps_at_hold, released_on),
  `recovery_days` (days whose share was cleared — banked, never lost).
- **Held cards are excluded from every due count** via `HELD_SQL` (`/api/review/due`,
  forecast, stats, goals) — NOT via `ACTIVE_SQL`; they aren't suspended and must not
  count as suspended. Scheduling is untouched.
- **The daily release tops up, it never adds** (`_top_up`): quota minus released cards
  still unreviewed (`reps = reps_at_hold`) or released today. A skipped day never
  makes the next one bigger. Kanji release in RTK order (primitives first); a released
  card's due_at becomes start-of-today + ord seconds so the queue serves that order.
- Ramp via `POST /api/recovery/settings` (applies from the next day) or the review
  done-screen steppers; `POST /api/recovery/extra` = "Do 10 more" now. `active:false`
  ends it: releases everything and restarts the drill plan's clock.
- With new_kanji_per_day > 0, `_recovery_state` adds an RTK countdown (`rtk_left`, `rtk_days`,
  `rtk_finish`; today's unmet quota counts as today) — the dock and done screen show it
  once the backlog is empty ("kanji-focused mode", from Nov 21: 30/day → Dec 9).
- While active: the dock shows only today's reviews (+ new kanji once
  new_kanji_per_day > 0) and "N queued · ~D days" / "N days cleared" — no word gate,
  drill rounds, plan pace or passage streak. The drills plan shows "paused", the
  low-yield button is hidden, the browsers say "queued" instead of "N days overdue".

## Kanji looked up while reading (recognition)

Kanji cards are keyword → kanji (production). There is deliberately **no recognition
deck** — it would double the kanji load. Instead, tapping a kanji tag in a passage is
recorded as "not recognised in context" (`kanji_lookups`, one row per kanji per passage
per logical day; `POST /api/kanji/lookup` via `KanjiCard.logLookup`). Effects:

- **Recovery order:** `_release` serves held kanji with an open lookup (`LOOKED_UP_SQL`,
  last `LOOKUP_WINDOW_DAYS` = 30) before RTK order. Same share size — reorder only.
- **Recognition quiz** (`KanjiCard.quiz`, `GET /api/kanji/lookups`): kanji alone →
  recall the keyword → card + the words it was met in. Knew it (space) clears it
  (`POST /api/kanji/lookups/clear`) until looked up again; Not yet (F) keeps it.
  Entry points: "Looked up (N)" on the kanji browser, a line on the review done screen.
- Nothing here touches SRS scheduling. The kanji card shows "Looked up while reading N times".

## Mining from video (Yomitan + asbplayer → `/ankiconnect`)

Immersion mining without Anki: `POST /ankiconnect` speaks enough AnkiConnect (v2 bare
results for Yomitan, v6 `{result, error}` for asbplayer) that both extensions treat Yomie as
Anki — deck `Yomie`, model `Yomie`, fields `Word Reading Meaning Sentence SentenceAudio
Picture WordAudio Source`. A note IS a vocab card (note id = card id; `card_data.mined`,
`image_url`, `source_url`, `source_title`). Yomitan `addNote` creates the card; asbplayer's
update-last-card (`findNotes added:1` → `updateNoteFields` + `storeMediaFile`) adds the
clip + screenshot. Media → `static/audio/mined/` (the persistent volume). Duplicates and
same-word spellings report `canAdd: false`. Public path in `lib/auth._PUBLIC`; auth is the
`key` field = `_anki_key()` (HMAC of SESSION_SECRET, copy on the droplet at `.anki_key`).
Mined cards have no `passage_id`, so they don't count toward the passage word gate; they
suspend on unknown kanji like any vocab card. Review shows the screenshot + "→ video".

## Shows — anime/TV from subtitle files (`lib/media.py`)

Native video was too hard to follow line by line, so a show's Japanese subtitle file
becomes an episode read like a passage, scene by scene, BEFORE/alongside watching:
`passage.html?media=<id>` (same word card, ≡ breakdown, Add, grammar chat, pitch).

- `media_episodes` (show, number, lines, scenes, summary, tokens, line_pitch, breakdowns,
  status new|preparing|ready|error, progress). Import: `scripts/import_subs.py "Show"
  files…` (episode number = last number in the filename; CC-style SRT: （name） speaker
  labels, 千明(ちあき) readings → `hints`, sound lines （風の音） → kind `sfx`, ♪ → `song`,
  breaths/laughs → `filler`; a line ending ― is joined to the next cue).
- **Prepare** (passage list button → `POST /api/media/{id}/prepare`, background thread,
  one at a time, ~15 min): Opus translates every line + splits scenes with a summary +
  sparse notes (Kansai dialect, slang, jokes); then the passage annotator
  (`annotate_text(extra_rules=MEDIA_RULES, context=…)`) in chunks of 22 lines, 5 in
  parallel; tokens are aligned back to their line (`tok.line`, `tok.gap` = a subtitle
  space before it). Resumable: translation and finished chunks are saved as they land.
  `/api/generate/status` reports `media_running` — **deploy gate covers both**.
- **Breakdowns are on demand** (`POST /api/media/{id}/breakdown`, cached in `breakdowns`)
  — most lines never need one.
- Word tints: green underline = in the deck (also under the other spelling — もの in the
  episode, 物 on the card — via `GET /api/media/{id}/collected`, the `_same_word_card`
  rule); dotted red = `series_eps` ≥ 4 (the stem
  appears in 4+ of the show's subtitle files) and not saved — worth mining.
- A word saved from an episode stores `media_episode`/`media_line`, the line with
  furigana, `sentence_translation`, `source_title` ("Yuru Camp 1 · 3:41"), and gets the
  line's breakdown written in the background (`fill_card_breakdown`). It's `mined`, so
  asbplayer ⇧⌃U attaches clip + still to it; `_anki_update` keeps the episode's sentence
  and label. asbplayer always targets the NEWEST card, so `_anki_update` first matches
  the subtitle it sends to a prepared line and routes the clip to every card saved from
  that line (`_anki_apply` per card) — save while reading, press ⇧⌃U whenever the line
  plays. The episode page tags those lines ⇧⌃U / ✓ clip (`GET /api/media/{id}/saved`).
  A prepared line with no card saved from it REFUSES the clip (error shown in asbplayer)
  rather than falling back to the newest card — that put clips on the wrong word.
  A word already in the deck mined from a new episode line: `canAddNotes` says yes and
  `addNote` appends the line to the existing card as a `same_sense` meaning
  (`_anki_add_sighting`) and returns that card's id. Yomitan cards whose sentence matches a prepared line (`find_line`, label/
  reading/punctuation-insensitive) get the same context. Review shows the English and
  "→ Yuru Camp 1 · 3:41" back to the line.

**Crunchyroll is DRM (EME): asbplayer cannot record it** — no clip, no screenshot, it says
"EME protection". So every card saved from an episode line gets the line read by TTS
(`media.line_audio`: token readings substituted like passages, female voice except
`MALE_SPEAKERS`, cached at `audio/media/<ep>/l<i>.mp3`), filled in the background with
the breakdown (`fill_card_breakdown`), only where `sentence_audio_url` is empty — a real
clip (asbplayer on a local video file) is never overwritten. The ⇧⌃U tags on the episode
page were dropped for this reason; lines you saved from show "saved".

## Sync Script (`scripts/sync.py`) — Bootstrap Only

Originally pulled known kanji from a local Anki RTK deck. Now used only for one-off backfills if needed. Kanji unlocking is primarily done through the in-app kanji browser (`POST /api/kanji/unlock`).

If re-running: requires AnkiConnect on `localhost:8765`, uses deck `"Remembering the Kanji 1, 6th edition (2200 kanji)"`, fields `Kanji` / `Heisig Number` / `Keyword`. Upserts to `known_kanji`. Run: `python scripts/sync.py`.

---

## Key Files

```
nihongo/
├── CLAUDE.md
├── docker-compose.yml          postgres + app + caddy
├── Dockerfile                  app image
├── Caddyfile                   reverse proxy + auto-TLS
├── api/
│   └── main.py                 FastAPI — all endpoints
├── lib/
│   ├── db.py                   Postgres helpers
│   ├── auth.py                 cookie-based password gate
│   ├── fsrs.py                 SM-2 scheduler (NOT FSRS — name is legacy)
│   ├── kanji.py                kanji scan, violation detection, sentence splitting
│   └── tts.py                  Google Cloud Neural2 TTS
├── scripts/
│   ├── generate.py             generation pipeline + arc episodes
│   ├── sync.py                 [legacy] Anki → DB bootstrap
│   ├── migrate_anki.py         one-off card migration
│   ├── export_anki.py          export helper
│   ├── parse_rtk.py            RTK data import
│   └── seed_primitive_intros.py
├── static/
│   ├── login.html              password gate
│   ├── index.html              passage list
│   ├── passage.html            reading view
│   ├── review.html             SRS review (2-button)
│   ├── vocab.html              vocab browser
│   ├── kanji.html              RTK browser
│   ├── stats.html              heatmap + forecast
│   ├── style.css
│   ├── track.js
│   ├── goal.js                 shared daily-goal widget (day boundary + bar)
│   ├── drills.html             mini-games (see Drills)
│   ├── drills-data.js          drill content + reading tables
│   ├── fonts/StrokeOrder.ttf
│   └── audio/                  TTS cache (gitignored)
└── .env                        DATABASE_URL, ANTHROPIC_API_KEY, GOOGLE_APPLICATION_CREDENTIALS,
                                APP_PASSWORD, SESSION_SECRET, POSTGRES_PASSWORD
```

**Start the server (local dev):**
```
.venv/bin/uvicorn api.main:app --reload --port 8000
```

**Production: see Deployment section above.**

---

## Things to remember when developing

- **Never take pitch accent from a model.** `lib/pitch` (dictionary + rules) is the source; a
  model value is only a fallback and is marked `pitch_source: 'model'`.
- **Pass `reading`, not `surface`**, to the TTS endpoint for words containing kanji — otherwise on-yomi is used. This is the #1 mistake to avoid in any new pronunciation hookup.
- **`lib/fsrs.py` is SM-2**, not FSRS — don't add stability/difficulty drift logic.
- **Card uniqueness** is `(card_type, item_key)`. Always use `ON CONFLICT DO NOTHING` when inserting.
- **Annotation prompt enforces tokenization rules** — quote characters must be standalone tokens. If a passage shows a merged token, it's an old passage from before the rule was added; fix surgically.
- **Every script line must end in 。！？.** All sentence splitters (lib/kanji, lib/tts,
  the passage.html mirror, the annotator's 。 tokens) ignore newlines, so an unterminated
  turn (pinned lines like 何名様ですか, a trailing …) merged into the next speaker's
  (one label, one clip, one breakdown). `run()` applies `terminate_lines` before speaker
  attribution, `restore_terminal_tokens` after annotation, and aborts if token groups,
  sentences and speaker labels disagree. Speakers come from the script labels
  (`speakers_from_labels`), not a model call. Old passages: `scripts/fix_line_breaks.py`.
- **Never let the proofreader touch kanji.** It has no view of the approved set; every
  kanji decision belongs to `find_violations` in phases 4 and 6.
- **Never prohibit ね.** It inherits politeness from its predicate; ね on 敬語 is correct.
- **Spoken-feature counts are Python's job.** Don't move them back into the prompt and
  trust the model to count — it doesn't.
- **`is_dialogue` is gone.** Every episode is a scene script. Episodes are dicts, not tuples.
- **Never hand-edit the kana whitelist.** Add the word to `SERVICE_LEXICON` (reading) or to
  `CORE_PHRASE_EXEMPT` (always-available) and let `build_kana_whitelist` derive membership.
- **One active passage per day.** `POST /api/generate` returns 409 `needs_confirm` when today's
  passage is unfinished; `{"replace": true}` regenerates the SAME episode and repoints the row.
  Passages are never queued — an unread backlog is what stalled this system before.
- **Static files** don't need a rebuild — but `docker compose up -d app` is harmless and the safe default.
- **The DB lives in a docker volume on the droplet.** There is no Railway anymore. The `DATABASE_URL` in local `.env` is stale and won't connect.
