"""
Parse rtk.pdf to extract kanji entries and populate kanji_data table.

Each entry has:
  frame_number, keyword, character, story, primitive_desc
"""
import sys
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pdfplumber
from lib.db import get_conn

PDF_PATH = Path(__file__).parent.parent / "rtk.pdf"

# Unicode ranges
KANJI_MIN = 0x4E00
KANJI_MAX = 0x9FFF
# Kangxi radicals map to their base CJK character
KANGXI_OFFSET = 0x2F00 - 0x4E00  # subtract this from Kangxi range to get CJK


def is_cjk(ch):
    return KANJI_MIN <= ord(ch) <= KANJI_MAX


def is_kangxi(ch):
    return 0x2F00 <= ord(ch) <= 0x2FD5


def first_kanji(text):
    """Return the first kanji (or kangxi→kanji) character found in text."""
    for ch in text:
        if is_cjk(ch):
            return ch
        if is_kangxi(ch):
            # Kangxi radicals (⼀ etc) – map to standard CJK block
            mapped = chr(ord(ch) - (0x2F00 - 0x4E00))
            if is_cjk(mapped):
                return mapped
    return None


def extract_all_text(pdf_path):
    lines = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if text:
                lines.extend(text.split("\n"))
    return lines


# Matches lines like "16 old" or "1 one" or "27 rising sun"
FRAME_RE = re.compile(r"^(\d{1,4})\s+([A-Za-z][A-Za-z '\-/]+)$")


def parse(lines):
    """
    Yield dicts: {rtk_index, keyword, character, story, primitive_desc}
    """
    entries = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m = FRAME_RE.match(line)
        if not m:
            i += 1
            continue

        frame_num = int(m.group(1))
        keyword = m.group(2).strip()

        # Skip if frame_num out of range or obviously not an entry
        if not (1 <= frame_num <= 2200):
            i += 1
            continue

        # Collect body lines until next frame header (or lesson header)
        body_lines = []
        j = i + 1
        while j < len(lines):
            next_line = lines[j].strip()
            if FRAME_RE.match(next_line):
                break
            if re.match(r"^Lesson \d+$", next_line):
                break
            body_lines.append(next_line)
            j += 1

        body = "\n".join(body_lines)

        # Find the kanji character — it's the first CJK/Kangxi char in body
        kanji_char = first_kanji(body)

        # Split story vs primitive_desc
        prim_start = body.find("As a primitive")
        if prim_start == -1:
            # Try alternate phrasing
            prim_start = body.find("as a primitive")

        if prim_start != -1:
            story = body[:prim_start].strip()
            primitive_desc = body[prim_start:].strip()
        else:
            story = body.strip()
            primitive_desc = None

        # Clean up: remove stroke-order lines (sequences of isolated kanji/chars)
        story = _remove_stroke_order_lines(story)
        if primitive_desc:
            primitive_desc = _remove_stroke_order_lines(primitive_desc)

        # Strip NUL chars
        story = (story or "").replace("\x00", "")
        primitive_desc = (primitive_desc or "").replace("\x00", "") or None
        entries.append({
            "rtk_index": frame_num,
            "keyword": keyword,
            "character": kanji_char,
            "story": story,
            "primitive_desc": primitive_desc,
        })

        i = j  # advance to next frame

    return entries


def _remove_stroke_order_lines(text):
    """Remove lines that are just stroke-order sequences (short lines of CJK chars)."""
    # Strip NUL and other non-printable chars
    text = text.replace("\x00", "").replace(" ", " ")
    result = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        # Skip lines that are mostly CJK characters with no Latin content
        latin_count = sum(1 for c in stripped if c.isascii() and c.isalpha())
        cjk_count = sum(1 for c in stripped if is_cjk(c) or is_kangxi(c))
        if cjk_count > 0 and latin_count == 0 and len(stripped) <= 20:
            continue
        result.append(line)
    return "\n".join(result).strip()


def save(entries, conn):
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO kanji_data (rtk_index, character, keyword, story, primitive_desc)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (rtk_index) DO UPDATE SET
                character = EXCLUDED.character,
                keyword = EXCLUDED.keyword,
                story = EXCLUDED.story,
                primitive_desc = EXCLUDED.primitive_desc
            """,
            [
                (e["rtk_index"], e["character"], e["keyword"], e["story"], e["primitive_desc"])
                for e in entries
            ],
        )
    conn.commit()


def main():
    print("Extracting text from PDF…")
    lines = extract_all_text(PDF_PATH)
    print(f"  {len(lines)} lines extracted")

    print("Parsing entries…")
    entries = parse(lines)
    print(f"  {len(entries)} entries parsed")

    # Quick sanity check
    with_char = sum(1 for e in entries if e["character"])
    without_char = [e for e in entries if not e["character"]]
    print(f"  {with_char} with kanji char, {len(without_char)} without")
    if without_char[:5]:
        print("  Missing char examples:", [(e["rtk_index"], e["keyword"]) for e in without_char[:5]])

    print("Saving to database…")
    conn = get_conn()
    save(entries, conn)
    conn.close()
    print("Done.")

    # Print a few samples
    for e in entries[:3]:
        print(f"  [{e['rtk_index']}] {e['keyword']} ({e['character']})")
        print(f"    story[:80]: {(e['story'] or '')[:80]}")


if __name__ == "__main__":
    main()
