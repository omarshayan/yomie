"""Pitch accent from a dictionary + accent rules (OpenJTalk), never from a model.

Two jobs:

  word_accent(word, reading)   one word's Tokyo accent type (0 = heiban, n = drops
                               after mora n), or None when the dictionary can't
                               vouch for it. Replaces asking Claude: on 230 vocab
                               cards the model disagreed with the dictionary 43% of
                               the time (歩く 0, 座る 3, 遠い 3 — all wrong).

  sentence_pitch(tokens)       a whole sentence as accent phrases with a high/low
                               level per mora, mapped back to token indices.

OpenJTalk's NJD frontend segments the text, looks up each word's accent, and its
rules join words into accent phrases (particles attach, verb endings move the
accent: たべる → たべました). We feed it OUR readings: wherever its reading of a
stretch of text disagrees with the annotation, the annotation wins (方 かた, 何 なん,
綿 めん) and that phrase is marked uncertain, because the accent attached to a
substituted reading is OpenJTalk's best guess, not a dictionary entry. Measured on
the existing passages: 7 of 315 kanji tokens disagree.

Sentence pitch is per-sentence data so the passage, the breakdown and the review
card all draw the same line. It is the STANDARD accent; the TTS voice decides its
own pitch and can occasionally differ from it.
"""
import re

import pyopenjtalk

_SMALL = set("ゃゅょぁぃぅぇぉゎャュョァィゥェォヮ")
_NON_KANA = re.compile(r"[^ぁ-ゖァ-ヺー]")
_MORA_END = {"a", "i", "u", "e", "o", "A", "I", "U", "E", "O", "N", "cl"}
_FUNCTION_POS = {"助詞", "助動詞"}

_ROW = {}
for _v, _chars in {"ア": "アカサタナハマヤラワガザダバパャァ", "イ": "イキシチニヒミリギジヂビピィ",
                   "ウ": "ウクスツヌフムユルグズヅブプュゥヴ", "エ": "エケセテネヘメレゲゼデベペェ",
                   "オ": "オコソトノホモヨロヲゴゾドボポョォ"}.items():
    for _c in _chars:
        _ROW[_c] = _v


def to_kata(s: str) -> str:
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in s or "")


def moras(kana: str) -> list:
    """Split kana into moras: small ゃゅょぁ… fuse with the one before; っ ん ー
    are moras of their own. Anything that isn't kana is dropped."""
    out = []
    for ch in _NON_KANA.sub("", kana or ""):
        if ch in _SMALL and out:
            out[-1] += ch
        else:
            out.append(ch)
    return out


def _norm(kana: str) -> str:
    """Compare readings as sounds: ゆうぐれ = ユーグレ, めい = メー, は(particle) = ワ."""
    out = []
    for c in to_kata(_NON_KANA.sub("", kana or "")):
        prev = _ROW.get(out[-1]) if out else None
        if c == "ー" and prev:
            c = prev
        elif c == "ウ" and prev == "オ":
            c = "オ"
        elif c == "イ" and prev == "エ":
            c = "エ"
        out.append(c)
    return "".join(out).replace("ヲ", "オ").replace("ヅ", "ズ").replace("ヂ", "ジ")


def _same(ours: str, theirs: str) -> bool:
    """Same sounds — allowing a final は/へ in our reading (the particle, as
    written) against OpenJTalk's ワ/エ (the particle, as said): は, こんばんは."""
    a, b = _norm(ours), _norm(theirs)
    if a == b:
        return True
    return bool(a) and len(a) == len(b) and a[:-1] == b[:-1] and (a[-1], b[-1]) in {("ハ", "ワ"), ("ヘ", "エ")}


def _pron(node) -> str:
    return (node.get("pron") or "").replace("’", "")


def _levels(pos: int, acc: int) -> int:
    """1 = high, 0 = low for the mora at 1-based position `pos` of a phrase with
    accent type `acc` (standard Tokyo rules)."""
    if acc == 0:
        return int(pos != 1)
    if acc == 1:
        return int(pos == 1)
    return int(pos != 1 and pos <= acc)


def _phrases_from_labels(labels) -> list:
    """[(mora_count, accent_type)] per accent phrase, read from the full-context
    labels: a mora ends at a vowel / N / cl phoneme; A:a1+a2+a3 gives the mora's
    position in its phrase (a2 == 1 starts a phrase), F:f1_f2 the phrase's length
    and accent type."""
    phrases = []
    for lab in labels:
        p = re.search(r"\-(.+?)\+", lab).group(1)
        if p in ("sil", "pau") or p not in _MORA_END:
            continue
        a2 = int(re.search(r"/A:[\-\d]+\+(\d+)\+", lab).group(1))
        f2 = int(re.search(r"/F:\d+_(\d+)", lab).group(1))
        if a2 == 1 or not phrases:
            phrases.append([0, f2])
        phrases[-1][0] += 1
    return [tuple(p) for p in phrases]


def word_accent(word: str, reading: str | None = None):
    """Accent type of one word (any inflected form), or None if the dictionary
    can't vouch for it: unknown reading, a reading that disagrees with ours, a bare
    particle/auxiliary (no accent of its own), or more than one accent phrase."""
    if not word:
        return None
    try:
        nodes = [n for n in pyopenjtalk.run_frontend(word) if moras(_pron(n))]
    except Exception:
        return None
    if not nodes or all(n.get("pos") in _FUNCTION_POS for n in nodes):
        return None
    if reading and not _same(reading, "".join(_pron(n) for n in nodes)):
        return None
    if len(nodes) == 1:
        acc = nodes[0].get("acc")
        n = len(moras(_pron(nodes[0])))
        return acc if isinstance(acc, int) and 0 <= acc <= n else None
    phrases = _phrases_from_labels(pyopenjtalk.make_label(nodes))
    return phrases[0][1] if len(phrases) == 1 else None


SPELLING_MODEL = "claude-opus-5-5"
_KANA_ONLY = re.compile(r"^[ぁ-ゖァ-ヺー]+$")
_HIRAGANA = re.compile(r"[ぁ-ゖ]")


def needs_spelling(tok) -> bool:
    """A content word written in kana that OpenJTalk can't read as one word."""
    s = tok.get("surface") or ""
    if not (_KANA_ONLY.match(s) and _HIRAGANA.search(s)) or tok.get("accent_spelling"):
        return False
    try:
        nodes = [n for n in pyopenjtalk.run_frontend(s) if moras(_pron(n))]
    except Exception:
        return False
    if all(n.get("pos") in _FUNCTION_POS for n in nodes):
        return False
    return len(nodes) != 1


def spelling_ok(spelling: str, reading: str) -> bool:
    """A spelling is usable only if OpenJTalk reads it back as our reading."""
    if not spelling or not re.search(r"[一-鿿]", spelling):
        return False
    try:
        pron = "".join(_pron(n) for n in pyopenjtalk.run_frontend(spelling))
    except Exception:
        return False
    return _same(reading, pron)


def lookup_spellings(items, client=None) -> dict:
    """{surface: kanji spelling} for kana words, from one Claude call.

    items: [(surface, sentence)] — the sentence disambiguates homophones (はし).
    The spelling is only ever used to look the word up in the accent dictionary,
    and spelling_ok() rejects any the dictionary doesn't read back as our reading,
    so a wrong answer costs a missing pitch line, never a wrong one."""
    items = list(dict.fromkeys(items))
    if not items:
        return {}
    import json
    import anthropic
    client = client or anthropic.Anthropic()
    listing = "\n".join(f"{i + 1}. {w} — 「{s}」" for i, (w, s) in enumerate(items))
    schema = {
        "type": "object",
        "properties": {"spellings": {"type": "array", "items": {
            "type": "object",
            "properties": {"word": {"type": "string"}, "spelling": {"type": "string"}},
            "required": ["word", "spelling"], "additionalProperties": False}}},
        "required": ["spellings"], "additionalProperties": False,
    }
    resp = client.messages.create(
        model=SPELLING_MODEL,
        max_tokens=16000,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        system=(
            "Each line is a Japanese word written in kana, followed by the sentence it "
            "appears in. Give the same word spelled the standard dictionary way with "
            "kanji — keep its inflection and okurigana exactly as written (おいて → 置いて, "
            "まど → 窓, さようで → 左様で). Rare kanji are fine. If the word is normally "
            "written only in kana, return it unchanged. One entry per line, word copied "
            "exactly."
        ),
        messages=[{"role": "user", "content": listing}],
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        return {}
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        rows = json.loads(text).get("spellings", [])
    except ValueError:
        return {}
    return {r["word"]: r["spelling"] for r in rows if r.get("word") and r.get("spelling")}


def add_accent_spellings(tokens, sentences, client=None) -> int:
    """Set tok['accent_spelling'] on kana words that need one. sentences: the
    token groups (lists of token dicts) so each word is asked about in context.
    Returns how many tokens got a spelling."""
    sent_of = {}
    for g in sentences:
        text = "".join(t.get("surface") or "" for t in g)
        for t in g:
            sent_of[id(t)] = text
    want = [t for t in tokens if needs_spelling(t)]
    found = lookup_spellings([(t["surface"], sent_of.get(id(t), "")) for t in want], client)
    n = 0
    for t in want:
        sp = found.get(t["surface"])
        if sp and sp != t["surface"] and spelling_ok(sp, _token_reading(t)):
            t["accent_spelling"] = sp
            n += 1
    return n


def apply_pitch(tokens: list, raw_text: str, client=None) -> list:
    """Everything a passage needs, in place on its tokens, plus the sentence lines.

    - kana words get an accent_spelling (looked up, verified)
    - each token's pitch_accent comes from the dictionary where it has an answer
      (pitch_source 'dict'); otherwise the annotator's value stays ('model')
    - returns one sentence_pitch entry (or None) per sentence group, in the same
      order as group_tokens_into_sentences — the order of breakdowns and audio."""
    from lib.kanji import group_tokens_into_sentences
    groups = group_tokens_into_sentences(tokens, raw_text=raw_text)
    try:
        add_accent_spellings(tokens, groups, client)
    except Exception as e:                      # spelling is an improvement, not a requirement
        print(f"  accent spellings skipped ({e})")
    for t in tokens:
        reading = _token_reading(t)
        if not reading:
            continue
        acc = word_accent(t.get("accent_spelling") or t.get("surface"), reading)
        if acc is not None:
            t["pitch_accent"], t["pitch_source"] = acc, "dict"
        elif t.get("pitch_accent") is not None:
            t["pitch_source"] = "model"
    pos = {id(t): i for i, t in enumerate(tokens)}
    return [sentence_pitch(g, [pos[id(t)] for t in g]) for g in groups]


def _token_reading(tok) -> str:
    """The token's spoken kana: its reading, or the surface when that is already
    kana (particles, kana-forced words). '' for punctuation."""
    r = tok.get("reading") or ""
    if moras(r):
        return r
    s = tok.get("surface") or ""
    return s if moras(s) and not re.search(r"[一-鿿]", s) else ""


def sentence_pitch(tokens: list, indices: list | None = None):
    """Accent phrases for one sentence.

    tokens: the sentence's tokens, in order. indices: their positions in the
    passage's token list (defaults to 0..n-1) — stored so the page can map a mora
    back to its word.

    Returns {"moras": [[kana, token_index, high], …],
             "phrases": [[start, length, accent, uncertain], …]}
    or None when the sentence can't be aligned (e.g. OpenJTalk rewrote the text).
    """
    indices = indices if indices is not None else list(range(len(tokens)))
    # OpenJTalk's dictionary is keyed by kanji spellings: まど alone comes out as
    # ま + ど and さようで as さ + よう. A word written in kana (its kanji not yet
    # unlocked) is looked up by its accent_spelling instead — never shown.
    spelled = [t.get("accent_spelling") or t.get("surface") or "" for t in tokens]
    text = "".join(spelled)
    if not moras(text) and not re.search(r"[一-鿿]", text):
        return None
    try:
        nodes = pyopenjtalk.run_frontend(text)
    except Exception:
        return None
    if "".join(n.get("string", "") for n in nodes) != text:
        return None

    # Cut points both segmentations share → units that hold whole tokens AND whole
    # NJD nodes, so a unit's reading can be compared and, if need be, replaced.
    tok_cuts, pos = [0], 0
    for s in spelled:
        pos += len(s)
        tok_cuts.append(pos)
    node_cuts, pos = [0], 0
    for n in nodes:
        pos += len(n.get("string", ""))
        node_cuts.append(pos)
    cuts = sorted(set(tok_cuts) & set(node_cuts))

    new_nodes, units = [], []   # units: (token positions, mora count, uncertain)
    ti = ni = 0
    for start, end in zip(cuts, cuts[1:]):
        unit_toks, unit_nodes = [], []
        while ti < len(tokens) and tok_cuts[ti + 1] <= end:
            unit_toks.append(ti); ti += 1
        while ni < len(nodes) and node_cuts[ni + 1] <= end:
            unit_nodes.append(nodes[ni]); ni += 1
        ours = "".join(_token_reading(tokens[i]) for i in unit_toks)
        theirs = "".join(_pron(n) for n in unit_nodes)
        uncertain = False
        if moras(ours) and not _same(ours, theirs):
            # Our annotation wins. Merge the unit's nodes into one carrying our
            # reading; keep the first node's accent if it still fits.
            head = dict(unit_nodes[0])
            kata = to_kata(ours)
            n = len(moras(kata))
            head.update(string="".join(x.get("string", "") for x in unit_nodes),
                        pron=kata, read=kata, mora_size=n)
            if not (isinstance(head.get("acc"), int) and 0 <= head["acc"] <= n):
                head["acc"] = 0
            unit_nodes = [head]
            uncertain = True
        new_nodes.extend(unit_nodes)
        units.append((unit_toks, sum(len(moras(_pron(x))) for x in unit_nodes), uncertain))

    try:
        phrases = _phrases_from_labels(pyopenjtalk.make_label(new_nodes))
    except Exception:
        return None
    total = sum(n for n, _ in phrases)
    if total != sum(u[1] for u in units):
        return None

    # Moras → tokens. Within a unit, each token takes as many moras as its own
    # reading has; if that doesn't add up, the whole unit goes to its first
    # token that has a reading.
    mora_rows, uncertain_at = [], []
    for unit_toks, count, uncertain in units:
        per_tok = [(i, moras(_token_reading(tokens[i]))) for i in unit_toks]
        per_tok = [(i, m) for i, m in per_tok if m]
        if sum(len(m) for _, m in per_tok) != count:
            if not per_tok or count == 0:
                if count:
                    return None
                continue
            first = per_tok[0][0]
            kana = moras(to_kata("".join("".join(m) for _, m in per_tok))) or ["・"] * count
            kana = (kana + ["・"] * count)[:count]
            per_tok = [(first, kana)]
        for i, ms in per_tok:
            for m in ms:
                mora_rows.append([m, indices[i]])
                uncertain_at.append(uncertain)

    out_moras, out_phrases, k = [], [], 0
    for length, acc in phrases:
        for p in range(1, length + 1):
            kana, tok = mora_rows[k + p - 1]
            out_moras.append([kana, tok, _levels(p, acc)])
        out_phrases.append([k, length, acc, int(any(uncertain_at[k:k + length]))])
        k += length
    return {"moras": out_moras, "phrases": out_phrases}
