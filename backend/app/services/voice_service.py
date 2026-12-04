"""Speech-to-text and streamed text-to-speech on top of the OpenAI API."""

from __future__ import annotations

import logging
import re
import struct
from collections.abc import Iterator

from openai import OpenAIError

from app.config import settings
from app.llm.client import get_openai_client

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 10 * 1024 * 1024
MIN_AUDIO_BYTES = 800  # shorter than this is a tap, not speech
MAX_AUDIO_SECONDS = 180  # only enforceable for WAV, whose header carries the length
MAX_SPEAK_CHARS = 4000
FIRST_CHUNK_CHARS = 140  # keep the first piece small so playback starts fast
CHUNK_CHARS = 400

VOICES = frozenset(
    {"alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer"}
)
_LANG_RE = re.compile(r"^[a-z]{2,3}$")
LANGUAGE_NAMES = {
    "en": "English", "hi": "Hindi", "kn": "Kannada", "ta": "Tamil", "te": "Telugu",
    "ml": "Malayalam", "mr": "Marathi", "bn": "Bengali", "gu": "Gujarati", "pa": "Punjabi",
}


class VoiceError(Exception):
    """Safe-to-show error: `status` and `message` are returned to the client."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def normalize_language(raw: str | None) -> str | None:
    """'kn-IN' -> 'kn'. Anything that isn't a plain language code is ignored."""
    code = (raw or "").strip().lower().split("-")[0].split("_")[0]
    return code if _LANG_RE.match(code) else None


def sniff_audio(data: bytes) -> tuple[str, str]:
    """Return (extension, mime) from magic bytes; the client-declared type is not trusted."""
    head = data[:16]
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm", "audio/webm"
    if head[:4] == b"OggS":
        return "ogg", "audio/ogg"
    if head[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if data[4:8] == b"ftyp":
        return "mp4", "audio/mp4"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3", "audio/mpeg"
    raise VoiceError(415, "Unsupported audio format. Use webm, ogg, mp4, wav or mp3.")


def _wav_seconds(data: bytes) -> float | None:
    try:
        byte_rate = struct.unpack_from("<I", data, 28)[0]
        if byte_rate <= 0:
            return None
        return max(0, len(data) - 44) / byte_rate
    except struct.error:
        return None


def validate_audio(data: bytes) -> tuple[str, str]:
    if len(data) > MAX_AUDIO_BYTES:
        raise VoiceError(413, "Audio is too large (max 10 MB).")
    if len(data) < MIN_AUDIO_BYTES:
        raise VoiceError(400, "Recording was too short. Please try again.")
    ext, mime = sniff_audio(data)
    if ext == "wav":
        seconds = _wav_seconds(data)
        if seconds is not None and seconds > MAX_AUDIO_SECONDS:
            raise VoiceError(413, "Recording is too long.")
    return ext, mime


def transcribe(data: bytes, language: str | None = None) -> str:
    ext, mime = validate_audio(data)
    client = get_openai_client()
    kwargs: dict = {"model": settings.openai_stt_model, "file": (f"speech.{ext}", data, mime)}
    lang = normalize_language(language)
    if lang:
        kwargs["language"] = lang
    try:
        out = client.audio.transcriptions.create(**kwargs)
    except OpenAIError as e:
        logger.warning("Transcription failed: %s", e.__class__.__name__)
        raise VoiceError(502, "Could not transcribe audio. Please try again.") from e
    return (getattr(out, "text", "") or "").strip()


# ---- text preparation for speech -------------------------------------------

_CODE_FENCE = re.compile(r"```.*?```", re.S)
_URL = re.compile(r"https?://\S+")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
_CITATION = re.compile(r"\[\s*\d+(?:\s*[,\-–]\s*\d+)*\s*\]")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_LIST_MARK = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.M)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|`|~~)")
_TABLE_BAR = re.compile(r"\|")
_SENT_SPLIT = re.compile(r"(?<=[.!?।॥])\s+")


def clean_for_speech(text: str) -> str:
    text = _CODE_FENCE.sub(" ", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _CITATION.sub("", text)
    text = _HEADING.sub("", text)
    text = _LIST_MARK.sub("", text)
    text = _TABLE_BAR.sub(" ", text)
    text = _EMPHASIS.sub("", text)
    text = re.sub(r"\s*\n\s*", ". ", text)  # line breaks become a spoken pause
    text = re.sub(r"\.(\s*\.)+", ".", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        return ""
    return text if text[-1] in ".!?।॥" else text + "."


def split_for_streaming(text: str) -> list[str]:
    """Sentence-aligned pieces; a short first piece so audio starts quickly."""
    pieces: list[str] = []
    buf = ""
    for sentence in _SENT_SPLIT.split(text):
        limit = FIRST_CHUNK_CHARS if not pieces else CHUNK_CHARS
        while len(sentence) > CHUNK_CHARS:  # a single huge "sentence": wrap on spaces
            cut = sentence.rfind(" ", 0, CHUNK_CHARS)
            cut = cut if cut > 0 else CHUNK_CHARS
            if buf:
                pieces.append(buf)
                buf = ""
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if buf and len(buf) + len(sentence) + 1 > limit:
            pieces.append(buf)
            buf = sentence
        else:
            buf = f"{buf} {sentence}".strip()
    if buf:
        pieces.append(buf)
    return [p for p in pieces if p]


def speak_stream(text: str, voice: str | None, language: str | None) -> Iterator[bytes]:
    """Yield MP3 bytes piece by piece. Raises VoiceError before the first byte only."""
    spoken = clean_for_speech(text)
    if not spoken:
        raise VoiceError(400, "Nothing to read aloud.")
    pieces = split_for_streaming(spoken[:MAX_SPEAK_CHARS])
    chosen = voice if voice in VOICES else settings.openai_tts_voice
    lang = normalize_language(language)
    kwargs: dict = {"model": settings.openai_tts_model, "voice": chosen, "response_format": "mp3"}
    if lang and settings.openai_tts_model.startswith("gpt-"):
        name = LANGUAGE_NAMES.get(lang, lang)
        kwargs["instructions"] = f"Speak clearly and calmly in {name}."
    client = get_openai_client()

    def gen() -> Iterator[bytes]:
        try:
            for i, piece in enumerate(pieces):
                with client.audio.speech.with_streaming_response.create(
                    input=piece, **kwargs
                ) as resp:
                    for chunk in resp.iter_bytes(chunk_size=4096):
                        if chunk:
                            yield chunk
        except OpenAIError as e:
            # Headers are already sent; end the stream and let the player stop.
            logger.warning("TTS stream aborted: %s", e.__class__.__name__)

    # Pull the first chunk eagerly so an immediate API failure becomes a clean 502.
    stream = gen()
    try:
        first = next(stream)
    except StopIteration:
        raise VoiceError(502, "Could not generate audio.") from None

    def chained() -> Iterator[bytes]:
        yield first
        yield from stream

    return chained()
