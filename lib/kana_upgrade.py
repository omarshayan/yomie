"""Kana words grow into kanji — in passages, as in the vocab deck.

A passage is written with the kanji known on the day it was generated, so a word whose
kanji came later sits in kana (わたして, まど, ていしょく) long after it could be read.
upgrade_passages() rewrites those tokens once every kanji of their usual spelling is
known: token surface + base, raw_text, sentence breakdowns, and the sentences stored on
vocab cards mined from the passage. Readings don't change, so audio and pitch stay valid.

Which words get kanji, and which spelling:
  - kana_forced tokens (whitelisted scene words) carry the spelling in `base` already.
  - other kana content words are asked once (lookup_kanji_forms — the same two-pass
    "does NHK normally write it this way?" check the kana vocab cards use) and the
    answer is cached in kana_spellings, null included: さよう / いたす / ください stay kana.
    Only words whose candidate spelling (token.accent_spelling) is fully known are asked,
    so a word isn't asked about until it could be upgraded.

Run after every generation (scripts/generate.py) and by scripts/upgrade_passage_kana.py.
"""
import re
import json

CJK = re.compile(r'[一-鿿々]')
KANJI_FORM_MODEL = "claude-sonnet-4-6"


def lookup_kanji_forms(words: list) -> dict:
    """{id: kanji spelling or None} for [{"id", "kana", "meaning"}]."""
    if not words:
        return {}
    import anthropic as _ant
    listing = "\n".join(f'{w["id"]}\t{w["kana"]}\t{w["meaning"]}' for w in words)
    resp = _ant.Anthropic().messages.create(
        model=KANJI_FORM_MODEL,
        max_tokens=4000,
        system=(
            "For each Japanese word (id, kana, English meaning) decide whether everyday modern "
            "Japanese — NHK News, newspapers, signs, menus — normally writes it WITH kanji. If so, "
            "give that spelling (わたす→渡す, まど→窓, ていしょく→定食, みどり→緑). For homophones "
            "use the spelling of the meaning given (つく 'to turn on'→点く, 'to arrive'→着く).\n"
            "Return null unless ALL of these hold:\n"
            "1. every kanji is a jōyō kanji AND is used with a reading listed for it in the jōyō "
            "table (so NOT 如何 いかが, 左様 さよう, 畏まる, 宜しい, 貰う, 仄か, 鮪, 胡麻, 側 そば);\n"
            "2. kanji is the usual written form, not merely possible. Words normally written in "
            "kana stay null: grammatical and auxiliary uses (なる, できる, ほど, いただく, もらう, "
            "ください), set service phrases (かしこまりました, よろしい, いかが, さようでございます), "
            "demonstratives and pronouns, most adverbs (もう, すぐ, ゆっくり), mimetics, "
            "interjections, katakana loanwords;\n"
            "3. you are confident.\n"
            "Reply with ONLY a JSON object mapping id to spelling or null."),
        messages=[{"role": "user", "content": listing}],
    )
    raw = re.sub(r"```\w*\s*", "", resp.content[0].text.strip()).strip().rstrip("`")
    data = json.loads(raw)

    # Second, narrower pass over every proposed spelling: one yes/no question each.
    # The first pass alone kept proposing spellings that exist but aren't how the
    # word is normally written (点く for a light coming on, 畏まる, ただ今).
    proposed = {str(w["id"]): (w, data.get(str(w["id"]))) for w in words if data.get(str(w["id"]))}
    if proposed:
        ask = "\n".join(f'{i}\t{w["kana"]}\t{form}\t{w["meaning"]}' for i, (w, form) in proposed.items())
        vresp = _ant.Anthropic().messages.create(
            model=KANJI_FORM_MODEL,
            max_tokens=2000,
            system=(
                "Each line: id, a Japanese word in kana, a proposed kanji spelling, its meaning. "
                "Answer true ONLY if NHK News and major newspapers normally write this word in this "
                "meaning with exactly this kanji spelling — i.e. the kana form would look unusual "
                "there. Answer false if kana is the usual or an equally common form (e.g. つく for a "
                "light, かしこまる, ただいま, もらう, なる), if a kanji is used with a non-jōyō reading, "
                "or if you are unsure. Reply with ONLY a JSON object mapping id to true/false."),
            messages=[{"role": "user", "content": ask}],
        )
        vraw = re.sub(r"```\w*\s*", "", vresp.content[0].text.strip()).strip().rstrip("`")
        verdict = json.loads(vraw)
        data = {i: (form if verdict.get(i) is True else None) for i, (w, form) in proposed.items()}

    out = {}
    for w in words:
        form = data.get(str(w["id"]))
        # Sanity: must contain a kanji, and its okurigana must end the kana reading
        # (渡す / わたす both end in す) — rejects a spelling of a different word.
        if form and CJK.search(form):
            tail = re.sub(r"^.*[一-鿿々]", "", form)
            out[w["id"]] = form if w["kana"].endswith(tail) else None
        else:
            out[w["id"]] = None
    return out


def _ensure_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS kana_spellings (
            kana TEXT NOT NULL,
            meaning TEXT NOT NULL,
            kanji_form TEXT,
            asked_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (kana, meaning)
        )""")


def _kana_base(t):
    return t.get("base_reading") or t.get("base") or ""


def _meaning(t):
    return (t.get("base_definition") or t.get("definition") or "").strip()


def kanji_surface(surface, form, kana):
    """わたしてくれた + 渡す/わたす → 渡してくれた. None if the surface isn't this word.
    The shared okurigana (す) marks where the kanji stem ends; a leading お/ご stays."""
    k = 0
    while k < min(len(form), len(kana)) and form[-1 - k] == kana[-1 - k]:
        k += 1
    kanji_stem, kana_stem = form[:len(form) - k], kana[:len(kana) - k]
    if not kanji_stem or not CJK.search(kanji_stem) or not kana_stem:
        return None
    prefix = ""
    if not surface.startswith(kana_stem) and surface[:1] in "おご" and surface[1:].startswith(kana_stem):
        prefix, surface = surface[0], surface[1:]
    if not surface.startswith(kana_stem):
        return None
    return prefix + kanji_stem + surface[len(kana_stem):]


def _replace_text(text, old, new, html=False, reading=None):
    """Replace old→new outside tags (and outside <rt>…</rt> in sentence HTML)."""
    if not text or len(old) < 2:
        return text
    if not html:
        return text.replace(old, new)
    parts = re.split(r'(<rt>.*?</rt>|<[^>]+>)', text)
    rep = f"<ruby>{new}<rt>{reading}</rt></ruby>" if reading else new
    return "".join(p if p.startswith("<") else p.replace(old, rep) for p in parts)


def upgrade_passages(conn, lookup=lookup_kanji_forms, dry_run=False, log=print):
    """Rewrite kana tokens whose kanji spelling is now fully known. Returns
    [(passage title, old surface, new surface)]. Commits unless dry_run."""
    with conn.cursor() as cur:
        _ensure_table(cur)
        cur.execute("SELECT character FROM known_kanji")
        known = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT kana, meaning, kanji_form FROM kana_spellings")
        cache = {(k, m): f for k, m, f in cur.fetchall()}
        cur.execute("SELECT id, title, raw_text, tokens, sentence_breakdowns FROM passages ORDER BY generated_at")
        passages = cur.fetchall()

    def all_known(s):
        return all(c in known for c in CJK.findall(s))

    # Ask about every not-yet-cached word that could be upgraded today.
    ask = {}
    for _, _, _, tokens, _ in passages:
        for t in tokens or []:
            s, sp = t.get("surface") or "", t.get("accent_spelling") or ""
            if CJK.search(s) or t.get("kana_forced") or not sp or not CJK.search(sp) or not all_known(sp):
                continue
            key = (_kana_base(t), _meaning(t))
            if key[0] and key not in cache:
                ask[key] = True
    if ask:
        items = [{"id": i, "kana": k, "meaning": m} for i, (k, m) in enumerate(ask)]
        forms = {}
        for i in range(0, len(items), 80):
            forms.update(lookup(items[i:i + 80]))
        with conn.cursor() as cur:
            for w in items:
                f = forms.get(w["id"])
                cache[(w["kana"], w["meaning"])] = f
                cur.execute("""INSERT INTO kana_spellings (kana, meaning, kanji_form) VALUES (%s, %s, %s)
                               ON CONFLICT DO NOTHING""", (w["kana"], w["meaning"], f))
        conn.commit()                       # the answers are kept even on a dry run
        log(f"  kana spellings asked: {len(items)}, kanji: "
            + ", ".join(f'{w["kana"]}→{forms[w["id"]]}' for w in items if forms.get(w["id"])))

    changes = []
    for pid, title, raw, tokens, breakdowns in passages:
        tokens, breakdowns = tokens or [], breakdowns or []
        swaps, cursor, out = [], 0, []
        for t in tokens:
            s = t.get("surface") or ""
            new = None
            if s and not CJK.search(s):
                if t.get("kana_forced"):
                    form = t.get("base") or ""
                else:
                    form = cache.get((_kana_base(t), _meaning(t)))
                if form and all_known(form):
                    new = kanji_surface(s, form, _kana_base(t))
            # raw_text: tokens appear in order; labels and spaces sit between them.
            pos = raw.find(s, cursor) if s else -1
            if pos < 0:
                if new:
                    log(f"  {title}: {s} not found in text — skipped")
                continue
            if new:
                out.append(raw[cursor:pos] + new)
                t["kana_upgraded_from"] = s
                if t.get("base") == _kana_base(t) or t.get("kana_forced"):
                    t["base"] = form
                t["surface"], t["kana_forced"] = new, False
                swaps.append((s, new, t.get("reading") or s, _kana_base(t), form))
            else:
                out.append(raw[cursor:pos + len(s)])
            cursor = pos + len(s)
        if not swaps:
            continue
        raw = "".join(out) + raw[cursor:]
        for old, new, _, kb, form in swaps:
            breakdowns = [_replace_text(_replace_text(b, old, new), kb, form) if isinstance(b, str) else b
                          for b in breakdowns]
            changes.append((title, old, new))
        log(f"  {title}: " + ", ".join(f"{o}→{n}" for o, n, *_ in swaps))
        if dry_run:
            continue
        with conn.cursor() as cur:
            cur.execute("""UPDATE passages SET raw_text=%s, tokens=%s::jsonb, sentence_breakdowns=%s::jsonb,
                                  kanji_coverage = ARRAY(SELECT DISTINCT unnest(kanji_coverage || %s::text[]))
                           WHERE id=%s""",
                        (raw, json.dumps(tokens, ensure_ascii=False), json.dumps(breakdowns, ensure_ascii=False),
                         sorted({c for _, n, *_ in swaps for c in CJK.findall(n)}), pid))
            # Sentences stored on cards mined from this passage.
            cur.execute("""SELECT id, card_data FROM cards WHERE card_type='vocab'
                           AND (card_data->>'passage_id' = %s OR card_data->'meanings' @> %s::jsonb)""",
                        (str(pid), json.dumps([{"passage_id": str(pid)}])))
            for cid, cd in cur.fetchall():
                for obj in [cd] + list(cd.get("meanings") or []):
                    if obj.get("passage_id") != str(pid):
                        continue
                    for old, new, reading, kb, form in swaps:
                        obj["sentence_plain"] = _replace_text(obj.get("sentence_plain"), old, new)
                        obj["sentence_html"] = _replace_text(obj.get("sentence_html"), old, new, True, reading)
                        obj["sentence_breakdown"] = _replace_text(
                            _replace_text(obj.get("sentence_breakdown"), old, new), kb, form)
                cur.execute("UPDATE cards SET card_data=%s::jsonb WHERE id=%s",
                            (json.dumps(cd, ensure_ascii=False), cid))
    if not dry_run:
        conn.commit()
    else:
        conn.rollback()
    return changes
