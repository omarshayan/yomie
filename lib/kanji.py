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


def find_sentence(text, word):
    for sent in split_sentences(text):
        if word in sent:
            return sent
    return text
