#!/usr/bin/env python3
"""
Seed primitive_introductions table using Claude's RTK knowledge.
Run once: python scripts/seed_primitive_intros.py
"""
import sys, json, re
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

import anthropic
from lib.db import get_conn

client = anthropic.Anthropic()

PROMPT = """You have detailed knowledge of James Heisig's "Remembering the Kanji 1" (RTK), 6th edition.

Throughout RTK, before groups of kanji that share a new primitive element, Heisig inserts a standalone
primitive introduction block — marked with an asterisk (*) — explaining the new element: its visual form,
alternate names, any variant shapes, and how to visualize it for use in upcoming kanji.

For example, before the first kanji using the "wheat" element (禾), RTK introduces it with something like:
"* wheat: This primitive looks like the character for tree (木) but with a drop added at the top,
representing a head of grain bowing in the wind. It can also mean cereal."

Give me as many of these standalone primitive introductions as you can recall from RTK Book 1,
formatted as a JSON array. Each entry should have:
- "rtk_index": the frame number of the FIRST kanji in RTK that uses this primitive as a component
  (NOT the frame number of the primitive's own kanji entry if it has one — the frame where it is
  first introduced AS a component in another kanji)
- "primitive_name": the name Heisig gives it (e.g. "wheat", "bound up", "St. Bernard dog")
- "character": the unicode character if it exists, else null
- "description": the introduction text in Heisig's style

Include both:
1. Primitives that are introduced from non-kanji elements (no frame of their own, like "drop", "ceiling")
2. Primitives whose own kanji appears later in the book but whose primitive meaning is introduced earlier

Be as accurate as possible to the actual RTK text. Return ONLY valid JSON, no markdown."""

print("Asking Claude Opus for RTK primitive introductions...")
msg = client.messages.create(
    model="claude-opus-4-7",
    max_tokens=8000,
    messages=[{"role": "user", "content": PROMPT}],
)

raw = msg.content[0].text.strip()
raw = re.sub(r'^```(?:json)?\s*', '', raw)
raw = re.sub(r'\s*```$', '', raw)

entries = json.loads(raw)
print(f"Got {len(entries)} entries from Claude")

conn = get_conn()
inserted = 0
skipped = 0
for e in entries:
    idx = e.get("rtk_index")
    desc = (e.get("description") or "").strip()
    name = e.get("primitive_name", "")
    if not idx or not desc:
        skipped += 1
        continue
    # Prepend the primitive name as a header if not already present
    if name and not desc.lower().startswith(name.lower()):
        desc = f"{name.upper()}\n{desc}"
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO primitive_introductions (rtk_index, description)
            VALUES (%s, %s)
            ON CONFLICT (rtk_index) DO UPDATE
            SET description = EXCLUDED.description, updated_at = NOW()
        """, (idx, desc))
    inserted += 1

conn.commit()
conn.close()
print(f"Inserted: {inserted}  Skipped: {skipped}")
