import re

KANJI_RANGE = set(range(0x4E00, 0x9FFF + 1))


def is_kanji(ch):
    return ord(ch) in KANJI_RANGE


def get_kanji(text):
    return [c for c in text if is_kanji(c)]


def tokenize(text):
    """Segment by character type — good enough for violation scanning."""
    pattern = r'[一-鿿぀-ゟ゠-ヿｦ-ﾟ]+'
    tokens, pos = [], 0
    for m in re.finditer(pattern, text):
        if m.start() > pos:
            tokens.append(text[pos:m.start()])
        tokens.append(m.group())
        pos = m.end()
    if pos < len(text):
        tokens.append(text[pos:])
    return [t for t in tokens if t.strip()]


def find_violations(text, known_set):
    violations = []
    for word in tokenize(text):
        unknown = [k for k in get_kanji(word) if k not in known_set]
        if unknown:
            violations.append({"word": word, "unknown_kanji": unknown})
    return violations


def split_sentences(text):
    parts = re.split(r'(?<=[。！？])', text)
    return [p.strip() for p in parts if p.strip()]


# A script line opens with a speaker label: "シャヤ: …" / "入国審査官：…".
SPEAKER_LABEL_RE = re.compile(r'^[^\s:：]{1,12}[ \t]*[:：][ \t]*', re.M)

_LINE_CLOSERS = '」』）)'
_ASCII_END = {'?': '？', '!': '！'}


def terminate_lines(text):
    """Guarantee every non-empty line ends in 。！？ (before any closing quote).

    Every sentence splitter in the system — lib/kanji, lib/tts, the passage.html
    mirror, and the annotator's standalone 。 tokens — closes a sentence ONLY on
    。！？. A newline is invisible to them. So a script turn written without a
    terminator (pinned staff lines like 何名様ですか, a trailing setup ending in …)
    silently merged into the next speaker's turn: one sentence, one speaker label,
    one audio clip, one breakdown. Terminating every line makes line = boundary
    for all of them at once, without touching the splitters (and so without
    shifting the stored alignment of older passages)."""
    out = []
    for line in text.split('\n'):
        body = line.rstrip()
        core = body.rstrip(_LINE_CLOSERS)
        tail = body[len(core):]
        if core and core[-1] in _ASCII_END:
            body = core[:-1] + _ASCII_END[core[-1]] + tail
        elif core and core[-1] not in '。！？':
            body = core + '。' + tail
        out.append(body)
    return '\n'.join(out)


def sentences_spanning_lines(text):
    """Sentences that cross a line break — each one is two turns merged into one.

    A closer left over from the previous sentence (。」 then a newline) is not a
    merge: the token grouper attaches that 」 to the sentence it closes."""
    return [s for s in split_sentences(text) if '\n' in s.lstrip(_LINE_CLOSERS).strip()]


def drop_label_tokens(tokens, raw_text):
    """Remove tokens that are speaker labels (店員： / シャヤ：). Returns (tokens, n_dropped).

    Labels are script structure, not dialogue — the speaker is shown outside the text
    (the coloured bar on each line). When the annotator tokenizes one anyway, it
    renders INSIDE the sentence (店員いらっしゃいませ), becomes a tappable "word", and
    leaks into the breakdown. Walking tokens against raw_text: a token lying wholly
    inside a label span is dropped; the same word used in dialogue (店員 later in a
    line) lies outside every span and is kept."""
    spans = [(m.start(), m.end()) for m in SPEAKER_LABEL_RE.finditer(raw_text)]
    if not spans:
        return list(tokens), 0
    out, cursor, dropped = [], 0, 0
    for i, tok in enumerate(tokens):
        surf = tok.get('surface') or ''
        idx = raw_text.find(surf, cursor) if surf else -1
        if idx != -1:
            end = idx + len(surf)
            span = next(((a, b) for a, b in spans if a <= idx and end <= b), None)
            if span:
                # The line may OPEN with the label's own text: 「シャヤ：シャヤです。」.
                # A single シャヤ token here is the dialogue word, not the label —
                # it's the label only if the next token repeats it.
                nxt = tokens[i + 1].get('surface') if i + 1 < len(tokens) else None
                if raw_text.startswith(surf, span[1]) and nxt != surf:
                    cursor = span[1] + len(surf)
                    out.append(tok)
                    continue
                cursor = end
                dropped += 1
                continue
            cursor = end
        out.append(tok)
    return out, dropped


_PUNCT_GLOSS = {'。': 'sentence-ending period', '！': 'exclamation mark', '？': 'question mark'}


def restore_terminal_tokens(tokens, raw_text):
    """Insert a standalone punctuation token for every 。！？ in raw_text that no
    token covers.

    Token groups (the rendered sentences and the breakdowns) close only on a 。！？
    token, while audio segments close on the 。！？ in raw_text. If the annotator
    skips one, the two drift apart — one merged sentence on screen, two clips.
    Walking tokens against raw_text and filling the gaps makes the token stream
    carry exactly the boundaries raw_text has.

    Only a gap holding nothing but punctuation, whitespace and speaker labels is
    filled — a gap with real text means a token was mislocated, and filling it
    would duplicate 。 that later tokens already carry. The alignment check in
    generate.run() catches that case instead."""
    def punct(ch):
        gloss = _PUNCT_GLOSS[ch]
        return {"surface": ch, "base": ch, "reading": ch, "base_reading": ch,
                "pos": "other", "definition": gloss, "base_definition": gloss,
                "pitch_accent": None, "steps": None, "concept_tag": None,
                "grammar_note": None}

    def fill(gap):
        if re.sub(r'[\s。！？、…・「」『』（）()!?]', '', SPEAKER_LABEL_RE.sub('', gap)):
            return []
        return [punct(c) for c in gap if c in _PUNCT_GLOSS]

    out = []
    cursor = 0
    for tok in tokens:
        surf = tok.get('surface') or ''
        idx = raw_text.find(surf, cursor) if surf else -1
        if idx != -1:
            out.extend(fill(raw_text[cursor:idx]))
            cursor = idx + len(surf)
        out.append(tok)
    out.extend(fill(raw_text[cursor:]))
    return out


def group_tokens_into_sentences(tokens, raw_text=None):
    """Split a token list into sentences. Three eras of tokens to handle:

      1. New passages: 。 ！ ？ are standalone tokens (surface == '。')
      2. Mid-era passages: punctuation is appended to a compound token
         (e.g. surface == '言った。')
      3. Oldest passages: punctuation was stripped from tokens entirely
         (surface == '言った'; the period lives only in raw_text)

    Eras 1 and 2 are handled by detecting end-punct as the suffix of a token's
    surface. Era 3 requires `raw_text` — we walk tokens against raw_text,
    aligning each token to its position, and close the group whenever the
    gap between consecutive tokens contains an end-punct char."""
    END = {'。', '！', '？'}

    # Closing brackets/quotes that immediately follow a sentence-terminator
    # belong with the just-closed sentence, not a new one.
    CLOSERS = {'」', '』', ')', '）', '"', "'", '』'}

    # Eras 1 & 2 — punct lives in a token's tail
    has_terminal_punct = any(
        ((t.get('surface') or '').rstrip()[-1:] in END) for t in tokens
    )
    if has_terminal_punct:
        groups = []
        current = []
        just_closed = False
        for tok in tokens:
            surf = (tok.get('surface') or '').rstrip()
            if just_closed and surf in CLOSERS:
                # Attach this closer to the previous group
                groups[-1].append(tok)
                continue
            just_closed = False
            current.append(tok)
            if surf and surf[-1] in END:
                groups.append(current)
                current = []
                just_closed = True
        if current:
            groups.append(current)
        return groups

    # Era 3 fallback — align tokens to raw_text; punct lives in the gaps
    if not raw_text:
        return [list(tokens)]

    groups = []
    current = []
    cursor = 0
    for tok in tokens:
        surf = tok.get('surface', '')
        idx = raw_text.find(surf, cursor) if surf else cursor
        if idx == -1:
            # Token surface not found from cursor — append and keep going
            current.append(tok)
            continue
        gap = raw_text[cursor:idx]
        if current and any(c in END for c in gap):
            groups.append(current)
            current = []
        current.append(tok)
        cursor = idx + len(surf)
    if current:
        groups.append(current)
    return groups


def find_sentence(text, word):
    for sent in split_sentences(text):
        if word in sent:
            return sent
    return text


# ── Honorific お/ご on a noun's dictionary form ───────────────────────────────
# ご利用 is 利用 with the beautifying prefix; the word to learn is 利用, so the
# BASE form drops the prefix (the surface keeps it, and the card's sentence shows it
# in context). The annotator did this for お荷物 → 荷物 and ご試着 → 試着 but not for
# ご利用 / ご説明 / ご安心 / お時間 / お飲み物, so it is a rule here, not a request.
# Words where the prefix is part of the word as used are never stripped.
HONORIFIC_KEEP = {
    "お茶", "お金", "お釣り", "お釣", "お通し", "お願い", "お知らせ", "お土産", "お手洗い",
    "お湯", "お腹", "お菓子", "お酒", "お箸", "お皿", "お弁当", "お風呂", "お礼", "お祭り",
    "お手伝い", "お客", "お客様", "お客さん", "お一人様", "お二人様", "お子様", "お疲れ",
    "お世話", "お辞儀", "お盆", "お正月", "お祝い", "お陰", "お互い", "お代わり", "お休み",
    "お勘定", "お冷", "お絞り", "お手拭き", "お握り", "お見舞い", "お参り", "お化け",
    "ご飯", "ご馳走", "ご覧", "ご存知", "ご存じ", "ご無沙汰", "ご免", "ご主人", "ご両親",
    "ご苦労",
}
_HON_RE = re.compile(r"^[おご御]([一-鿿][一-鿿ぁ-ゖ]*)$")


# Headwords the annotator spells more than one way. みたい is the word (みたい！,
# みたいな, みたいに — the だ is the copula, often absent in speech), so みたいだ → みたい.
# ように is the adverbial form of ようだ, not a separate word — one card, both senses.
BASE_HEADWORD = {"みたいだ": "みたい", "ように": "ようだ"}


def strip_honorific(base, reading, pos=None):
    """(base, reading) with a productive お/ご prefix removed from a NOUN, else
    unchanged. Verbs (お持ちする, お待ちくださる) are humble/honorific patterns, not
    prefixed nouns, and are left alone, as is anything in HONORIFIC_KEEP. Also maps
    the few headwords in BASE_HEADWORD to their one spelling."""
    if base in BASE_HEADWORD:
        return BASE_HEADWORD[base], BASE_HEADWORD[base]
    if not base or base in HONORIFIC_KEEP:
        return base, reading
    if pos in ("verb", "auxiliary", "particle"):
        return base, reading
    m = _HON_RE.match(base)
    if not m or re.search(r"(ます|ました|ません|ましょう|です|する|した|して|ください|くださる"
                          r"|くださいませ|いたす|になる)$", base):
        return base, reading
    rest = m.group(1)
    if reading and reading[0] in "おご" and len(reading) > 1:
        reading = reading[1:]
    return rest, reading


_HON_NOTE_RE = re.compile(r"\s*[(（][^)）]*(?:honorific|prefix)[^)）]*[)）]", re.I)


def plain_definition(d):
    """Drop an "(honorific ご- prefix …)" note from a definition — once the base is 利用,
    the base's definition shouldn't describe a prefix it no longer has."""
    return _HON_NOTE_RE.sub("", d or "").strip() if d else d


def strip_honorific_tokens(tokens):
    """Apply strip_honorific to every token's base form in place (the surface keeps
    its prefix). Returns the number of tokens changed."""
    n = 0
    for tok in tokens:
        base = tok.get("base") or tok.get("surface") or ""
        reading = tok.get("base_reading") or tok.get("reading") or ""
        new_base, new_reading = strip_honorific(base, reading, tok.get("pos"))
        if new_base != base:
            tok["base"], tok["base_reading"] = new_base, new_reading
            tok["base_definition"] = plain_definition(tok.get("base_definition") or tok.get("definition"))
            n += 1
    return n
