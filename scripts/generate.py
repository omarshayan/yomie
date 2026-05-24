#!/usr/bin/env python3
"""
generate.py — Generate the next episode of Omar's Japan trip arc.

Usage:
    python scripts/generate.py              # auto-advance to next episode
    python scripts/generate.py --episode 3  # generate a specific episode
    python scripts/generate.py --dry-run    # print without saving
"""

import sys
import json
import random
import argparse
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import anthropic
from dotenv import load_dotenv
from lib.db import (get_conn, load_known_kanji, load_recent_grammar_tags,
                    load_recent_passages, load_recent_vocab_surfaces,
                    load_next_arc_episode, save_passage)
from lib.kanji import find_violations, get_kanji, find_sentence, split_sentences
from lib.tts import generate_passage_audio

load_dotenv()

MODEL           = "claude-sonnet-4-6"   # bulk tasks: scout, annotate, breakdowns, attribute
MODEL_HARD      = "claude-opus-4-7"     # constrained reasoning: generate + repair
MODEL_PROOFREAD = "claude-opus-4-7"     # grammar review
MAX_REPAIRS = 8
SOFT_VIOLATION_LIMIT = 0

# Ordered episodes — Omar's first trip to Japan.
# Each tuple: (slug, scene description, is_dialogue)
# Dialogue episodes include real back-and-forth exchanges; TTS uses two voices.
ARC_EPISODES = [
    ("arrival",        "stepping off the plane at Narita — the airport corridor, passport control, first steps on Japanese ground", False),
    ("narita-express", "boarding the Narita Express into the city, watching flat green rice fields give way to suburbs, Tokyo growing in the window", False),
    ("hotel-checkin",  "checking into the hotel — a short exchange at the front desk: Shaya gives his name, the staff confirms the room, hands over the key card", True),
    ("konbini-first",  "first visit to a convenience store — Shaya picks an onigiri and pays; a brief exchange with the cashier at the register", True),
    ("evening-walk",   "an evening walk around the hotel neighborhood — vending machines humming, a cat on a wall, the smell of something frying", False),
    ("first-morning",  "waking up early the first morning, jetlagged, stepping outside into cool air before the city is fully awake", False),
    ("coffee-shop",    "breakfast at a small neighborhood coffee shop — Shaya orders thick toast and coffee; a short exchange with the staff", True),
    ("subway-first",   "taking the subway for the first time — Shaya asks a station worker which line to take; a brief helpful exchange before boarding", True),
    ("shrine-visit",   "a Shinto shrine — the stone gate, washing hands at the fountain, the sound of gravel underfoot", False),
    ("ramen-shop",     "lunch at a ramen shop — Shaya orders at the counter; a short exchange with the chef or staff about the bowl", True),
    ("shotengai",      "a covered shopping street in the afternoon — old narrow shops, the smell of yakitori, a man sweeping", False),
    ("depachika",      "the basement food hall of a department store — perfect packaged things behind glass, more food than you can process", False),
    ("vending-machine","stopping at a vending machine on a warm afternoon, choosing between ten different cold drinks", False),
    ("izakaya-night",  "an izakaya — Shaya orders drinks and small dishes; a warm back-and-forth with the staff, a little louder than expected", True),
    ("onsen",          "a public onsen — the changing room ritual, the heat of the water, the strange quiet that descends", False),
    ("day-trip",       "a day trip by train to a smaller town — a shorter platform, slower pace, nothing in particular to do", False),
    ("getting-lost",   "getting turned around — Shaya stops someone on the street and asks for directions back to the hotel; they help him", True),
    ("sushi-counter",  "sitting at a sushi counter — Shaya points and orders piece by piece; a few words with the chef between pieces", True),
    ("last-morning",   "the last morning — packing slowly, one more walk outside, noticing things you stopped noticing", False),
    ("heading-home",   "heading back to Narita on the train, the city passing in reverse, already starting to feel like memory", False),
]

# Grammar structures to bias toward
GRAMMAR_POOL = [
    ("te-iru-ongoing",   "ている as ONGOING ACTION (食べている, 歩いている)"),
    ("te-iru-resultant", "ている as RESULTANT STATE (落ち着いている, 開いている)"),
    ("te-iku",           "ていく — action moving forward/away from now"),
    ("te-kuru",          "てくる — action that has been building and arrives toward now"),
    ("nagara",           "ながら — simultaneous action, same subject"),
    ("tai",              "たい — want to (treat as feeling adjective, not just desire)"),
    ("temo",             "ても — even if / concessive"),
    ("tara",             "たら — conditional (when/if X happens)"),
    ("node",             "ので — reason, softer than から"),
    ("ba",               "ば — conditional (if X were the case)"),
]

client = anthropic.Anthropic()


# ── Prompt builders ────────────────────────────────────────────────────────────

def kanji_string(known_set):
    return "".join(sorted(known_set))


def pick_grammar_hint(recent_tags):
    candidates = [(tag, desc) for tag, desc in GRAMMAR_POOL
                  if recent_tags.get(tag, 0) < 3]
    if not candidates:
        candidates = GRAMMAR_POOL
    return random.choice(candidates)


def format_violations(text, violations):
    lines = []
    for v in violations:
        sentence = find_sentence(text, v["word"])
        unknown_str = "、".join(v["unknown_kanji"])
        lines.append(
            f'  - "{v["word"]}" — unknown kanji: {unknown_str} — in sentence: 「{sentence}」'
        )
    return "\n".join(lines)


def all_unknown_kanji(violations):
    seen = set()
    for v in violations:
        seen.update(v["unknown_kanji"])
    return seen


# ── Claude calls ───────────────────────────────────────────────────────────────

def scout_vocabulary(known_set, scene):
    system = f"""A Japanese learner knows exactly these kanji and no others:
{kanji_string(known_set)}

A word is SAFE if every kanji in it is in that list, or if it uses no kanji at all.
A word is UNSAFE if it contains even one kanji not in that list.

For the scene below, list 60 safe Japanese words/short phrases — nouns, verbs, adjectives, adverbs.
Include common particles and function words too.
Be conservative: if you're unsure whether a word's kanji are all approved, use the kana-only form or skip it.
Include a good mix so a full natural sentence can be built from this list alone.

Format: one entry per line — Japanese word only, no romanization, no English.

Scene: {scene}"""

    msg = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        system=system,
        messages=[{"role": "user", "content": "List the safe vocabulary."}],
    )
    return msg.content[0].text.strip()


def validate_vocabulary(vocab_raw, known_set):
    safe = []
    for line in vocab_raw.strip().splitlines():
        word = line.strip().split()[0] if line.strip() else ""
        if not word:
            continue
        if not find_violations(word, known_set):
            safe.append(word)
    return safe


def generate_text(known_set, grammar_hint, episode_num, scene, vocab_list, prev_passages,
                  recent_surfaces=None, is_dialogue=False):
    tag, desc = grammar_hint

    # Build continuity context from previous passages
    context_block = ""
    if prev_passages:
        prev_lines = []
        for p in reversed(prev_passages):  # oldest first
            ep = p["arc_episode"]
            if ep is not None and ep < episode_num:
                ep_label = ARC_EPISODES[ep][0] if ep < len(ARC_EPISODES) else f"episode {ep}"
                prev_lines.append(f'[{ep_label}] {p["raw_text"]}')
        if prev_lines:
            context_block = f"""
Previous episodes from this trip (for natural continuity — subtle callbacks welcome, never forced):
{chr(10).join(prev_lines)}
"""

    dialogue_block = ""
    if is_dialogue:
        dialogue_block = """
DIALOGUE INSTRUCTIONS:
This episode includes real spoken exchanges. Write actual dialogue using 「」 quotation marks.
- 2–3 narrative sentences plus 2–4 short spoken lines (total 80–130 characters)
- Make each spoken line its own sentence ending with 。or 。」
- Keep the exchange natural — not a textbook drill
- Shaya's speech and other characters' speech both use 「」
"""

    system = f"""You write Japanese reading passages for a student learning with Heisig RTK.

You are writing Episode {episode_num + 1} of a first-person travel journal. The narrator is Shaya (シャヤ), a young American man on his first trip to Japan. He is observant, slightly uncertain, genuinely curious. Write from inside his experience — specific sensory details, small honest moments, not tourist-brochure descriptions. If the narrator refers to himself by name, use シャヤ.

Style:
- Past tense, reflective (recounting the day)
- Sound like a real person, not a textbook
- No English words, no romaji, no explanations in the output
{dialogue_block}
HARD RULE: Every kanji character you write must be from the approved set below. No exceptions.
- Pure kana words are always fine.
- If an idea needs an unknown kanji, change what you're describing.
- Do NOT substitute kana for kanji (でんわ for 電話 is not acceptable — change the content instead).

Approved kanji:
{kanji_string(known_set)}

Safe vocabulary (every word here has been verified — all kanji are approved):
{vocab_list}

Use these words as your primary word pool. You may also freely use kana-only words and particles.
Do NOT introduce kanji words outside this list unless you are certain every kanji is in the approved set.

LENGTH TARGET — important:
- Aim for roughly 120–180 Japanese characters total (about 4–6 short sentences).
- Do not write a long passage. Brevity + concrete imagery beats length.
- Stop when the scene has landed one clear moment. No filler.

VOCABULARY NOVELTY — important:
The words below have appeared in recent episodes. Treat them as STRONGLY DISCOURAGED for this passage:
{", ".join(sorted(recent_surfaces)) if recent_surfaces else "(none yet)"}

You may use one or two of those if the scene truly requires them, but actively reach for synonyms and alternative phrasings the reader hasn't seen yet. The point is to grow the reader's vocabulary, not echo it.

Grammar hint (include naturally if it fits — never force it):
{desc}
{context_block}
Scene for this episode: {scene}

Output ONLY the Japanese passage."""

    msg = client.messages.create(
        model=MODEL_HARD,
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": "Write the passage."}],
    )
    return msg.content[0].text.strip()


def repair_text(text, violations, known_set, accumulated_forbidden):
    forbidden_str = "".join(sorted(accumulated_forbidden))
    violations_text = format_violations(text, violations)

    system = f"""You are fixing a Japanese passage that used forbidden kanji.

FORBIDDEN kanji (must not appear anywhere in your output):
{forbidden_str}

These kanji are not known by the learner. Do not use them, and do not write them in kana either — change what the sentence describes entirely.

Approved kanji (everything else is either kana or one of these):
{kanji_string(known_set)}"""

    user = f"""Passage:
{text}

Violations to fix:
{violations_text}

Rewrite the entire passage. Fix only the violating sentences; keep all clean sentences identical.
Output ONLY the corrected Japanese text."""

    msg = client.messages.create(
        model=MODEL_HARD,
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return msg.content[0].text.strip()


def kana_fallback(text, violations):
    """
    Last-resort: rewrite each violating word as kana (hiragana for native words,
    katakana for loanwords), preserving conjugation. Leave the rest of the text
    untouched. Used only after the repair loop is exhausted.
    """
    items = "\n".join(f"- {v['word']}  (unknown kanji: {' '.join(v['unknown_kanji'])})" for v in violations)
    system = """You are converting specific Japanese words from kanji to kana,
preserving conjugation. Output the corrected passage and nothing else.

Rules:
- For each listed word, replace it with its hiragana reading (or katakana for loanwords).
- Preserve conjugation exactly. e.g. 乗り込んだ → のりこんだ, 座った → すわった, 腰を下ろす → こしをおろす.
- Do NOT change any other word in the passage.
- Do NOT add or remove sentences.
- Output the full passage with those substitutions made."""
    user = f"""Words to convert to kana (only these):
{items}

Passage:
{text}"""
    msg = client.messages.create(
        model=MODEL_HARD,
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return msg.content[0].text.strip()


def proofread_text(text, known_set):
    """
    Opus reviews every sentence for grammatical completeness and naturalness.
    Returns (corrected_text, was_changed, notes).
    """
    system = f"""You are a Japanese grammar expert reviewing a short passage written for a language learner.

Your job: ensure every sentence is correct before a student reads it. Incorrect Japanese is worse than no Japanese.

Check each sentence for ALL of the following:
1. GRAMMATICALLY COMPLETE — every sentence must have a main predicate (a verb or copula that closes the sentence). A noun phrase with no verb (e.g. 「パスポートを見せて進んだ職員」) is NOT a sentence — it is a fragment. Fix it.
2. GRAMMATICALLY NATURAL — correct particles, natural word order, no awkward constructions a native speaker would not say.
3. SEMANTICALLY COHERENT — the sentence makes sense and the subject/object relationships are clear.
4. SUBJECT CLARITY — if a dropped subject (∅が) would cause genuine ambiguity about who is doing what, restructure to clarify.

HARD CONSTRAINT: You may only use these kanji — no others:
{kanji_string(known_set)}
If a fix would require an unknown kanji, restructure using kana or different vocabulary.

Output format — STRICT:
- First line of output must be the start of the corrected passage. No preamble, no analysis, no "Checking each sentence" notes.
- After the full corrected passage, a blank line, then "NOTES:" followed by a one-sentence summary (or "NOTES: ok" if unchanged).
- Do NOT include any commentary, reasoning, or per-sentence breakdown before the passage."""

    msg = client.messages.create(
        model=MODEL_PROOFREAD,
        max_tokens=4096,
        system=system,
        messages=[{"role": "user", "content": f"Passage to review:\n{text}"}],
    )
    response = msg.content[0].text.strip()

    # Split passage from notes
    if "NOTES:" in response:
        parts = response.split("NOTES:", 1)
        corrected = parts[0].strip()
        notes = parts[1].strip()
    else:
        corrected = response.strip()
        notes = ""

    # Sanity check: if corrected is empty or wildly different length, keep original
    if not corrected or len(corrected) < len(text) * 0.3:
        return text, False, "proofread returned unusable output — kept original"

    was_changed = corrected != text
    return corrected, was_changed, notes


def attribute_speakers(raw_text):
    """Label each sentence 'shaya' or 'other' for TTS voice selection."""
    sentences = split_sentences(raw_text)
    if not sentences:
        return []

    system = """Label each sentence for text-to-speech voice selection.

The narrator/protagonist is Shaya (シャヤ), a young American man. Other characters are people he meets.

Rules:
- 'shaya' = narration OR dialogue Shaya himself speaks
- 'other' = dialogue spoken by another character (staff, strangers, etc.)

Look for 「」 quotation marks and context to determine speaker. Narration lines are always 'shaya'.

Output one label per line (just the word 'shaya' or 'other'), in sentence order. Nothing else."""

    numbered = "\n".join(f"{i+1}. {s}" for i, s in enumerate(sentences))
    msg = client.messages.create(
        model=MODEL,
        max_tokens=256,
        system=system,
        messages=[{"role": "user", "content": numbered}],
    )
    labels = []
    for line in msg.content[0].text.strip().splitlines():
        line = re.sub(r'^\d+[.)]\s*', '', line.strip()).lower()
        labels.append('other' if 'other' in line else 'shaya')
    while len(labels) < len(sentences):
        labels.append('shaya')
    return labels[:len(sentences)]


BREAKDOWN_SYSTEM = """You are explaining a Japanese sentence to an English speaker learning with Cure Dolly's method.

Give a full structural breakdown in three parts:

**STRUCTURE** — one line showing the skeleton: who does what, in the form [∅が / Xは] [Y を/に] [verb-chain]. Mark dropped subjects as ∅が.

**HOW IT WORKS** — walk through the sentence left to right. For each piece: what it IS structurally, why it is allowed to attach to what came before, and what it contributes. Explain the chain of inflections as structural decisions — don't just label them, explain the mechanism. Use **bold** for the Japanese word being discussed. Reference the actual words throughout.

**PLAIN ENGLISH** — one natural English translation.

Be precise. Be specific to this sentence only. Do not give general grammar lessons."""


def generate_breakdowns(raw_text, tokens):
    parts = re.findall(r'[^。！？]+[。！？]?', raw_text)
    parts = [p.strip() for p in parts if p.strip()]

    sent_lengths = [len([c for c in p if c not in '。！？']) for p in parts]
    groups = []
    tok_idx = 0
    for length in sent_lengths:
        group = []
        chars = 0
        while tok_idx < len(tokens) and chars < length:
            chars += len(tokens[tok_idx]['surface'])
            group.append(tokens[tok_idx])
            tok_idx += 1
        groups.append(group)

    breakdowns = []
    for sentence, group in zip(parts, groups):
        token_summary = ', '.join(f"{t['surface']} ({t.get('pos','')})" for t in group)
        msg = client.messages.create(
            model=MODEL,
            max_tokens=1024,
            system=BREAKDOWN_SYSTEM,
            messages=[{"role": "user", "content": f"Sentence: {sentence}\nTokens: {token_summary}"}],
        )
        breakdowns.append(msg.content[0].text.strip())

    return breakdowns


def generate_title(episode_num, slug):
    # e.g. "Ep. 1 — Arrival"
    label = slug.replace("-", " ").title()
    return f"Ep. {episode_num + 1} — {label}"


def annotate_text(text):
    system = f"""Analyze each token in this Japanese text and return a JSON array.

Full text for context: {text}

TOKENIZATION RULES — important:
- Quote characters 「 」 『 』 must ALWAYS be standalone tokens. Never merge them with the words they surround. e.g. 「もうすぐ着く」 → ["「", "もうすぐ", "着く", "」"], not a single "「もうすぐ着く」" token.
- Other punctuation (。、!?…—) likewise gets its own token.
- Each verb/adverb/noun is its own token, even inside dialogue.

For each token return:
  "surface"      — text as written
  "base"         — dictionary form
  "reading"      — hiragana reading of surface form
  "pos"          — noun | verb | i-adj | na-adj | adverb | particle | auxiliary | conjunction | other
  "definition"      — the meaning of this token AS IT APPEARS in this sentence (contextual gloss — e.g. "while holding" for 持ちながら). Used for grammar notes.
  "base_definition" — dictionary definition of the BASE form, always uninflected (e.g. "to hold; to carry" for 持つ). Used on review cards. For uninflected words where surface == base, same as definition.
  "base_reading"    — hiragana reading of the BASE form (e.g. "もつ" for 持つ, NOT "もちながら"). For uninflected words where surface == base, same as reading.
  "pitch_accent" — integer or null (0=heiban, 1=atamadaka, n=drops after nth mora)
  "steps"        — for inflected/compound verb forms ONLY (see rules below)
  "concept_tag"  — string or null (e.g. te-iru-resultant, te-iku, te-kuru, nagara, tai, temo, tara)
  "grammar_note" — see rules below

═══ STEPS — structural chain rules ═══
Each step must explain THREE things:
  1. What this form IS structurally (not just its name)
  2. Why it is ALLOWED to attach to what came before
  3. What it CONTRIBUTES to the chain — what new meaning/property it adds

Each step object MUST include all four fields: "from", "to", "rule", "detail".
- "from": the form at the start of this step (e.g. "歩く")
- "to": the form at the end of this step (e.g. "歩いて")
- "rule": short name of the rule (e.g. "te-form")
- "detail": full structural explanation (see below)

Bad step: {{"from": "歩く", "to": "歩いて", "rule": "te-form", "detail": "connects verb to next element"}}
Good step: {{"from": "歩く", "to": "歩いて", "rule": "te-form", "detail": "て puts 歩く into its conjunctive (connector) state — a suspended, incomplete form that hands the verb off to whatever follows. It doesn't mean 'and then'; it means the action is held open. This open state is what allows auxiliaries like いく, くる, みる, もらう, いる to attach."}}

Bad step: {{"from": "歩いて", "to": "歩いていく", "rule": "ていく", "detail": "action moves away"}}
Good step: {{"from": "歩いて", "to": "歩いていく", "rule": "て + いく (directional auxiliary)", "detail": "いく (to go) attaches to the open て-form and acts as an auxiliary — it contributes the directionality of the action: movement AWAY from the current reference point in time or space. 歩いていく = the walking is going-away-ward, moving outward from where we are now."}}

Bad step: {{"from": "たずねて", "to": "たずねてみる", "rule": "てみる", "detail": "try doing"}}
Good step: {{"from": "たずねて", "to": "たずねてみる", "rule": "て + みる (try auxiliary)", "detail": "みる (to see/look) attaches to the suspended て-form of たずねる. As an auxiliary, みる contributes 'try X to see what happens' — the seeing is metaphorical: do the action and observe the result. The te-form is required because auxiliaries always attach to the conjunctive open state."}}

Bad step: {{"from": "みて", "to": "みよう", "rule": "volitional", "detail": "expresses intention"}}
Good step: {{"from": "みる", "to": "みよう", "rule": "volitional よう", "detail": "よう transforms the verb into the speaker's volitional — their will or intention directed at themselves ('let's', 'I'll'). It attaches to the masu-stem of みる (み → みよう). Combined with the てみる chain, the whole thing = 'let's try [asking]' — the volitional scopes over the entire compound."}}

═══ GRAMMAR_NOTE rules ═══
Required for: particles, auxiliaries, all inflected endings, any grammar construction
Optional for: plain uninflected nouns (skip unless non-obvious)

The note must explain the structural role in THIS sentence, not a dictionary definition.
Reference the actual words. Explain WHY the structure works, not just what it produces.

Particle notes:
- は: name what は sets as topic; explain it sits OUTSIDE the logical subject-object-verb engine; name what ∅が (dropped subject) is
- が: name exactly what が marks as the true grammatical subject
- を: state whether OBJECT or PATH TRAVERSAL; explain with the actual noun
- に: explain which role に is playing (location of existence, destination, recipient, time, etc.) with the actual noun
- まで: explain the endpoint or limit it marks, with the actual content
- も: in ても construction, explain that も attaches to the conjunctive て-form and contributes 'even' — the whole ても = 'even if/even having done X'
- と: state whether quotation marker, 'and', or conditional 'whenever'

Auxiliary/ending notes:
- ている: state ONGOING ACTION or RESULTANT STATE; explain why for THIS verb in THIS sentence
- ていく: explain the away-from-now directionality with the actual action
- てくる: explain the toward-now / arriving directionality with the actual action
- てみる: explain the 'try to see' metaphor with the actual action being tried
- てもらう/てくれる/てあげる: explain the giving/receiving direction relative to speaker
- たら/ば/と/なら: explain the specific condition and what follows from it, with actual sentence content
- ∅が: whenever subject is dropped, name what it is (usually speaker)
- Volitional: explain who the will is directed at and what action it scopes over

Skip punctuation tokens. Return ONLY a valid JSON array."""

    chunks = []
    stop_reason = None
    with client.messages.stream(
        model=MODEL,
        max_tokens=64000,
        system=system,
        messages=[{"role": "user", "content": f"Annotate this text:\n{text}"}],
    ) as stream:
        for text_chunk in stream.text_stream:
            chunks.append(text_chunk)
        final = stream.get_final_message()
        stop_reason = final.stop_reason
    raw = "".join(chunks).strip()
    raw = re.sub(r'^```(?:json)?\s*', '', raw)
    raw = re.sub(r'\s*```$', '', raw)
    if stop_reason == "max_tokens":
        raise RuntimeError(f"Annotation hit max_tokens ({len(raw)} chars). Passage may be too long; raise max_tokens or split.")
    return json.loads(raw)


def extract_grammar_tags(tokens):
    counts = {}
    for tok in tokens:
        tag = tok.get("concept_tag")
        if tag:
            counts[tag] = counts.get(tag, 0) + 1
    return counts


# ── Main pipeline ──────────────────────────────────────────────────────────────

_stage_cb = None  # optional: set by API to receive progress updates

def _emit(stage):
    if _stage_cb:
        try: _stage_cb(stage)
        except Exception: pass


def run(episode=None, dry_run=False):
    conn = get_conn()
    known_set = load_known_kanji(conn)
    recent_tags = load_recent_grammar_tags(conn)
    prev_passages = load_recent_passages(conn, n=3)
    recent_surfaces = load_recent_vocab_surfaces(conn, n=5)

    # Episode selection
    if episode is not None:
        episode_num = episode
    else:
        episode_num = load_next_arc_episode(conn)

    if episode_num >= len(ARC_EPISODES):
        print(f"Arc complete ({len(ARC_EPISODES)} episodes). Use --episode to regenerate one.")
        conn.close()
        return

    slug, scene, is_dialogue = ARC_EPISODES[episode_num]
    grammar_hint = pick_grammar_hint(recent_tags)

    print(f"Episode:       {episode_num + 1}/{len(ARC_EPISODES)} — {slug}")
    print(f"Scene:         {scene}")
    print(f"Dialogue:      {'yes' if is_dialogue else 'no'}")
    print(f"Grammar hint:  {grammar_hint[1]}")
    print(f"Known kanji:   {len(known_set)}")
    print()

    # Phase 1: scout + validate vocabulary
    _emit("Scouting vocabulary")
    print("Scouting safe vocabulary...")
    vocab_raw = scout_vocabulary(known_set, scene)
    safe_vocab = validate_vocabulary(vocab_raw, known_set)
    vocab_list = "\n".join(safe_vocab)
    print(f"  {len(safe_vocab)} words validated safe.")

    # Phase 2: generate
    _emit("Generating passage")
    print("Generating...")
    text = generate_text(known_set, grammar_hint, episode_num, scene, vocab_list, prev_passages,
                         recent_surfaces, is_dialogue=is_dialogue)
    print(f"  {text}")

    # Repair loop
    accumulated_forbidden = set()
    regenerations = 0
    MAX_REGENERATIONS = 2

    for i in range(MAX_REPAIRS):
        violations = find_violations(text, known_set)
        if not violations:
            print(f"  Clean after {i} repair(s).")
            break
        accumulated_forbidden.update(all_unknown_kanji(violations))
        print(f"  Repair {i + 1}: {len(violations)} violation(s) — "
              + ", ".join(f'{v["word"]}({",".join(v["unknown_kanji"])})' for v in violations))

        if i >= 2 and regenerations < MAX_REGENERATIONS:
            regenerations += 1
            print(f"  Too many violations — regenerating (attempt {regenerations})...")
            text = generate_text(known_set, grammar_hint, episode_num, scene, vocab_list, prev_passages,
                                 recent_surfaces, is_dialogue=is_dialogue)
            print(f"  → {text}")
            accumulated_forbidden = set()
            continue

        text = repair_text(text, violations, known_set, accumulated_forbidden)
        print(f"  → {text}")
    else:
        violations = find_violations(text, known_set)
        if violations:
            if len(violations) <= SOFT_VIOLATION_LIMIT:
                print(f"  Accepting {len(violations)} soft violation(s): "
                      + ", ".join(v["word"] for v in violations))
            else:
                print(f"  Repair loop exhausted with {len(violations)} violation(s) — applying kana fallback...")
                _emit("Kana fallback")
                try:
                    text = kana_fallback(text, violations)
                    print(f"  → {text}")
                    violations = find_violations(text, known_set)
                    if violations:
                        print(f"  ERROR: kana fallback still left {len(violations)} violation(s). Aborting.")
                        conn.close()
                        return
                    print("  Clean after kana fallback.")
                except Exception as e:
                    print(f"  ERROR: kana fallback failed: {e}. Aborting.")
                    conn.close()
                    return

    # Proofreading pass — Opus checks every sentence for grammar + completeness
    _emit("Proofreading")
    print("Proofreading (Opus)...")
    text, was_changed, notes = proofread_text(text, known_set)
    if was_changed:
        print(f"  Opus corrected the passage.")
        print(f"  Notes: {notes}")
        print(f"  → {text}")
        # Re-validate kanji after proofreading — loop until clean or fall back to kana
        for attempt in range(3):
            violations = find_violations(text, known_set)
            if not violations:
                break
            print(f"  Post-proofread repair {attempt + 1}: {len(violations)} violation(s) — "
                  + ", ".join(f'{v["word"]}({",".join(v["unknown_kanji"])})' for v in violations))
            text = repair_text(text, violations, known_set, set(all_unknown_kanji(violations)))
            print(f"  → {text}")
        else:
            violations = find_violations(text, known_set)
            if violations:
                print(f"  Post-proofread repair exhausted with {len(violations)} violation(s) — applying kana fallback...")
                try:
                    text = kana_fallback(text, violations)
                    print(f"  → {text}")
                    violations = find_violations(text, known_set)
                    if violations:
                        print(f"  ERROR: kana fallback still left {len(violations)} violation(s). Aborting.")
                        conn.close()
                        return
                except Exception as e:
                    print(f"  ERROR: kana fallback failed: {e}. Aborting.")
                    conn.close()
                    return
    else:
        print(f"  Notes: {notes}")

    # Speaker attribution (dialogue episodes only)
    sentence_speakers = None
    if is_dialogue:
        _emit("Attributing speakers")
        print("Attributing speakers...")
        sentence_speakers = attribute_speakers(text)
        print(f"  {sentence_speakers}")

    print()
    print(f"Final text: {text}")
    print()

    title = generate_title(episode_num, slug)
    print(f"  Title: {title}")

    _emit("Annotating tokens")
    print("Annotating tokens...")
    tokens = annotate_text(text)
    print(f"  {len(tokens)} tokens annotated.")

    _emit("Generating sentence breakdowns")
    print("Generating sentence breakdowns...")
    breakdowns = generate_breakdowns(text, tokens)
    print(f"  {len(breakdowns)} breakdown(s) generated.")

    kanji_coverage = set(c for c in text if c in known_set)
    grammar_tags = extract_grammar_tags(tokens)

    if dry_run:
        print()
        print("--- DRY RUN — not saving ---")
        print(json.dumps(tokens, ensure_ascii=False, indent=2))
        conn.close()
        return

    passage_id = save_passage(conn, text, tokens, kanji_coverage, grammar_tags,
                              title=title, sentence_breakdowns=breakdowns,
                              arc_episode=episode_num, sentence_speakers=sentence_speakers)

    _emit("Generating audio")
    print("Generating audio...")
    try:
        audio = generate_passage_audio(str(passage_id), text,
                                       sentence_speakers=sentence_speakers)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE passages SET audio_url=%s, sentence_audio_urls=%s::jsonb,"
                " sentence_speakers=%s::jsonb WHERE id=%s",
                (audio["audio_url"], json.dumps(audio["sentence_audio_urls"]),
                 json.dumps(sentence_speakers) if sentence_speakers else None,
                 passage_id),
            )
        conn.commit()
        print(f"  Audio generated.")
    except Exception as e:
        print(f"  Audio skipped ({e}). Add google-credentials.json to enable TTS.")
    print(f"  Saved passage {passage_id}")
    conn.close()
    return str(passage_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--episode", type=int, default=None,
                        help="Episode index (0-based). Default: auto-advance.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(episode=args.episode, dry_run=args.dry_run)
