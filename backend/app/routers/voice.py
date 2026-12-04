from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.services import voice_service
from app.services.auth import AuthUser
from app.services.rate_limit import rate_limited
from app.services.voice_service import VoiceError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/voice", tags=["voice"])


class TranscribeResponse(BaseModel):
    text: str


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=voice_service.MAX_SPEAK_CHARS)
    voice: str | None = Field(default=None, max_length=24)
    language: str | None = Field(default=None, max_length=12)


def _http(e: VoiceError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.message)


@router.post("/transcribe", response_model=TranscribeResponse)
def transcribe(
    audio: UploadFile = File(...),
    language: str | None = Form(default=None, max_length=12),
    _user: AuthUser = Depends(rate_limited("voice_stt", 20)),
):
    # Read one byte past the cap so oversized bodies are rejected without buffering all of it.
    data = audio.file.read(voice_service.MAX_AUDIO_BYTES + 1)
    try:
        return TranscribeResponse(text=voice_service.transcribe(data, language))
    except VoiceError as e:
        raise _http(e) from e
    except ValueError as e:  # missing API key etc.
        logger.error("Voice transcription unavailable: %s", e)
        raise HTTPException(status_code=503, detail="Voice is temporarily unavailable") from e


@router.post("/speak")
def speak(
    body: SpeakRequest,
    _user: AuthUser = Depends(rate_limited("voice_tts", 20)),
):
    try:
        stream = voice_service.speak_stream(body.text, body.voice, body.language)
    except VoiceError as e:
        raise _http(e) from e
    except ValueError as e:
        logger.error("Voice synthesis unavailable: %s", e)
        raise HTTPException(status_code=503, detail="Voice is temporarily unavailable") from e
    return StreamingResponse(
        stream,
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",  # tell proxies not to buffer the stream
        },
    )
