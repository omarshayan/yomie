import os
import re
import hashlib
from pathlib import Path

# Materialise Google credentials from env var if set (cloud deploys store the JSON
# as an env var rather than committing the file). Runs at import time so any entry
# point — FastAPI startup, scripts/generate.py, ad-hoc python — gets working creds.
_gc_json = os.getenv("GOOGLE_CREDS_JSON")
if _gc_json and not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
    _gc_path = "/tmp/google-credentials.json"
    if not os.path.exists(_gc_path):
        with open(_gc_path, "w") as _f:
            _f.write(_gc_json)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _gc_path

from google.cloud import texttospeech

VOICE_SHAYA = "ja-JP-Neural2-C"   # male  — narrator + Shaya's dialogue
VOICE_OTHER = "ja-JP-Neural2-B"   # female — other characters
AUDIO_DIR = Path(__file__).parent.parent / "static" / "audio"


def _client():
    return texttospeech.TextToSpeechClient()


def _synthesize(text: str, voice: str = VOICE_SHAYA, speaking_rate: float = 0.95,
                ssml: bool = False, language_code: str = "ja-JP") -> bytes:
    client = _client()
    response = client.synthesize_speech(
        input=(texttospeech.SynthesisInput(ssml=text) if ssml
               else texttospeech.SynthesisInput(text=text)),
        voice=texttospeech.VoiceSelectionParams(
            language_code=language_code,
            name=voice,
        ),
        audio_config=texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MP3,
            speaking_rate=speaking_rate,
        ),
    )
    return response.audio_content


# Pause between dialogue turns in the full-passage track.
TURN_PAUSE_MS = 650


def silence_mp3(ms: int) -> bytes:
    """An MP3 of pure silence in the same encoding as every clip (MPEG-2 L3, no
    ID3/Xing header), synthesized once and cached. Clips are raw frames, so they
    and this can be joined byte-for-byte into one valid stream."""
    path = AUDIO_DIR / "_silence" / f"{ms}.mp3"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_synthesize(f'<speak><break time="{ms}ms"/></speak>', ssml=True))
    return path.read_bytes()


def join_clips(clips: list[bytes], pause_ms: int = TURN_PAUSE_MS) -> bytes:
    """One track from per-sentence clips, a pause between each.

    The full passage used to be synthesized as ONE request in the narrator's voice,
    so a scene script played every speaker — staff included — as シャヤ. The
    per-sentence clips already carry the right voice each, so the full track is
    now just those, in order."""
    gap = silence_mp3(pause_ms)
    out = bytearray()
    for i, c in enumerate(clips):
        if i:
            out += gap
        out += c
    return bytes(out)


VOICE_EN = "en-US-Neural2-F"      # English title announcements on the listening page


def synthesize_english(text: str) -> bytes:
    """English speech in the same MP3 encoding as the Japanese clips (both MPEG-2 L3,
    no header), so an announcement joins onto a passage track byte-for-byte."""
    return _synthesize(text, voice=VOICE_EN, language_code="en-US", speaking_rate=1.0)


def synthesize_word(reading: str) -> bytes:
    """Synthesize a single word/reading. Returns raw MP3 bytes."""
    return _synthesize(reading, voice=VOICE_SHAYA, speaking_rate=0.9)


def split_sentences(text: str) -> list[str]:
    parts = re.findall(r'[^。！？]+[。！？]?', text)
    return [p.strip() for p in parts if p.strip()]


_END_PUNCT = "。！？"


# A script line opens with a speaker label: "シャヤ: …" / "入国審査官：…".
# The label is part of the rendered text but must never be spoken.
from lib.kanji import SPEAKER_LABEL_RE


def speaker_label_spans(raw_text: str) -> list[tuple[int, int]]:
    """Character spans of the speaker labels (label + colon + following space).

    Labels never contain 。！？, so removing them cannot change the sentence
    segmentation — the reconstructed sentence list stays aligned with
    `sentence_speakers` and the per-sentence audio urls."""
    return [(m.start(), m.end()) for m in SPEAKER_LABEL_RE.finditer(raw_text)]


def _strip_spans(text: str, start: int, spans: list[tuple[int, int]]) -> str:
    """Drop any characters of `text` (which begins at offset `start` in raw_text)
    that fall inside a label span."""
    if not spans:
        return text
    out = []
    for i, ch in enumerate(text):
        pos = start + i
        if not any(a <= pos < b for a, b in spans):
            out.append(ch)
    return "".join(out)


def spoken_sentences_from_tokens(tokens: list[dict], raw_text: str) -> list[str]:
    """
    Reconstruct each sentence as the exact readings the annotator assigned, so
    TTS speaks what the hover card shows. Google's engine otherwise guesses
    homograph readings from kanji surface (方 → ほう/かた, 白んで → しらんで/しろんで)
    and can disagree with the displayed reading.

    This is just raw_text with each token's surface substring replaced by its
    reading. Readings never contain 。！？, so the sentence boundaries are
    identical to split_sentences(raw_text) — keeping the sentence list aligned
    with `sentence_speakers` and the per-sentence audio urls across all token
    eras. Punctuation/quotes that aren't their own tokens (older passages) are
    preserved because we walk tokens against raw_text and keep the gaps verbatim.
    """
    spans = speaker_label_spans(raw_text)

    def in_label(a, b):
        return any(ls <= a and b <= le for ls, le in spans)

    parts = []
    cursor = 0
    for t in tokens:
        surface = t.get("surface", "") or ""
        reading = (t.get("reading") or "").strip() or surface

        idx = raw_text.find(surface, cursor) if surface else -1
        if idx != -1:
            # Verbatim gap (punct, quotes) minus any label characters it covers.
            parts.append(_strip_spans(raw_text[cursor:idx], cursor, spans))
            cursor = idx + len(surface)
            if in_label(idx, cursor):
                continue      # the token IS a speaker label — never spoken
        elif surface and surface[-1] in _END_PUNCT and not reading.endswith(surface[-1]):
            # surface not locatable (rare) but carries a terminal mark — keep it
            reading += surface[-1]

        parts.append(reading)

    parts.append(_strip_spans(raw_text[cursor:], cursor, spans))
    return split_sentences("".join(parts))


def generate_passage_audio(passage_id: str, raw_text: str,
                            sentence_speakers: list[str] | None = None,
                            tokens: list[dict] | None = None) -> dict:
    """
    Generate full passage audio + per-sentence audio.
    sentence_speakers: parallel list of 'shaya'|'other' per sentence.
    'shaya' (and None) → VOICE_SHAYA; 'other' → VOICE_OTHER.
    tokens: annotated tokens. When provided, audio is synthesized from the
    annotated readings (single source of truth with the hover card) rather than
    from the kanji surface. Strongly preferred — always pass tokens.
    """
    out_dir = AUDIO_DIR / passage_id
    out_dir.mkdir(parents=True, exist_ok=True)

    if tokens:
        sentences = spoken_sentences_from_tokens(tokens, raw_text)
        raw_sentences = split_sentences(raw_text)
        if len(sentences) != len(raw_sentences):
            # Grouping drifted from surface segmentation — speaker alignment is
            # keyed to surface sentences, so fall back to surface text.
            print(f"  [tts] sentence count mismatch (reading {len(sentences)} vs "
                  f"surface {len(raw_sentences)}); using surface text.")
            sentences = raw_sentences
    else:
        sentences = split_sentences(raw_text)

    def _versioned(url: str, data: bytes) -> str:
        # Content-hash cache-buster. Passage audio is rewritten in place at a
        # stable path when regenerated, so without this browsers/proxies keep
        # serving the old mp3. The ?v= changes only when the bytes change.
        return f"{url}?v={hashlib.md5(data).hexdigest()[:8]}"

    sentence_urls = []
    clips = []
    for i, sentence in enumerate(sentences):
        speaker = (sentence_speakers[i] if sentence_speakers and i < len(sentence_speakers)
                   else 'shaya')
        voice = VOICE_OTHER if speaker == 'other' else VOICE_SHAYA
        path = out_dir / f"s{i}.mp3"
        data = _synthesize(sentence, voice=voice)
        path.write_bytes(data)
        clips.append(data)
        sentence_urls.append(_versioned(f"/audio/{passage_id}/s{i}.mp3", data))

    # Full passage — the per-sentence clips joined, so every line keeps its
    # speaker's voice (see join_clips).
    full_bytes = join_clips(clips)
    (out_dir / "full.mp3").write_bytes(full_bytes)
    full_url = _versioned(f"/audio/{passage_id}/full.mp3", full_bytes)

    return {
        "audio_url": full_url,
        "sentence_audio_urls": sentence_urls,
    }
