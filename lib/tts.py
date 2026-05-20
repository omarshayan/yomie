import os
import re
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


def _synthesize(text: str, voice: str = VOICE_SHAYA, speaking_rate: float = 0.95) -> bytes:
    client = _client()
    response = client.synthesize_speech(
        input=texttospeech.SynthesisInput(text=text),
        voice=texttospeech.VoiceSelectionParams(
            language_code="ja-JP",
            name=voice,
        ),
        audio_config=texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MP3,
            speaking_rate=speaking_rate,
        ),
    )
    return response.audio_content


def synthesize_word(reading: str) -> bytes:
    """Synthesize a single word/reading. Returns raw MP3 bytes."""
    return _synthesize(reading, voice=VOICE_SHAYA, speaking_rate=0.9)


def split_sentences(text: str) -> list[str]:
    parts = re.findall(r'[^。！？]+[。！？]?', text)
    return [p.strip() for p in parts if p.strip()]


def generate_passage_audio(passage_id: str, raw_text: str,
                            sentence_speakers: list[str] | None = None) -> dict:
    """
    Generate full passage audio + per-sentence audio.
    sentence_speakers: parallel list of 'shaya'|'other' per sentence.
    'shaya' (and None) → VOICE_SHAYA; 'other' → VOICE_OTHER.
    """
    out_dir = AUDIO_DIR / passage_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # Full passage — narrator voice
    full_path = out_dir / "full.mp3"
    full_path.write_bytes(_synthesize(raw_text, voice=VOICE_SHAYA))

    sentences = split_sentences(raw_text)
    sentence_urls = []
    for i, sentence in enumerate(sentences):
        speaker = (sentence_speakers[i] if sentence_speakers and i < len(sentence_speakers)
                   else 'shaya')
        voice = VOICE_OTHER if speaker == 'other' else VOICE_SHAYA
        path = out_dir / f"s{i}.mp3"
        path.write_bytes(_synthesize(sentence, voice=voice))
        sentence_urls.append(f"/audio/{passage_id}/s{i}.mp3")

    return {
        "audio_url": f"/audio/{passage_id}/full.mp3",
        "sentence_audio_urls": sentence_urls,
    }
