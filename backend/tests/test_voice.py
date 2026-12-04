from __future__ import annotations

import asyncio
import io
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException, UploadFile
from pydantic import ValidationError

from app.routers import voice
from app.services import voice_service
from app.services.auth import AuthUser, require_user
from app.services.rate_limit import reset_rate_limits

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 2000
WAV_HEADER = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"fmt " + b"\x00" * 4 + b"\x00" * 8 + (16000).to_bytes(4, "little")


class FakeStreaming:
    def __init__(self, log, piece):
        self.log, self.piece = log, piece

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_bytes(self, chunk_size=4096):
        yield f"<{self.piece}>".encode()


class FakeClient:
    def __init__(self):
        self.calls: list[dict] = []
        self.transcribe_kwargs: dict | None = None
        outer = self

        class Transcriptions:
            def create(self, **kw):
                outer.transcribe_kwargs = kw
                return SimpleNamespace(text="  hello world  ")

        class Streaming:
            def create(self, **kw):
                outer.calls.append(kw)
                return FakeStreaming(outer.calls, kw["input"])

        self.audio = SimpleNamespace(
            transcriptions=Transcriptions(),
            speech=SimpleNamespace(with_streaming_response=Streaming()),
        )


@contextmanager
def fake_openai():
    fake = FakeClient()
    with patch.object(voice_service, "get_openai_client", return_value=fake):
        yield fake


USER = AuthUser("user_1", {})


def upload(data: bytes, name: str = "a.webm") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name)


def body_of(resp) -> bytes:
    async def collect() -> bytes:
        return b"".join([c async for c in resp.body_iterator])

    return asyncio.run(collect())


def dependency_calls(route) -> set:
    found, stack = set(), [route.dependant]
    while stack:
        d = stack.pop()
        found.add(d.call)
        stack.extend(d.dependencies)
    return found


class TestTextPrep(unittest.TestCase):
    def test_markdown_and_citations_stripped(self) -> None:
        raw = "## Tulsi\n- **Calms** Vata [1][2]\n- See [docs](https://x.io/a) and https://y.io\n```py\nprint(1)\n```"
        out = voice_service.clean_for_speech(raw)
        for bad in ("#", "**", "[1]", "http", "print", "```", "]("):
            self.assertNotIn(bad, out)
        self.assertIn("Calms Vata", out)
        self.assertIn("docs", out)

    def test_no_double_punctuation(self) -> None:
        self.assertEqual(voice_service.clean_for_speech("Really?"), "Really?")
        self.assertEqual(voice_service.clean_for_speech("Done"), "Done.")

    def test_first_chunk_is_small_and_order_preserved(self) -> None:
        sentences = [f"Sentence number {i} is here." for i in range(60)]
        pieces = voice_service.split_for_streaming(" ".join(sentences))
        self.assertLessEqual(len(pieces[0]), voice_service.FIRST_CHUNK_CHARS + 40)
        self.assertTrue(all(len(p) <= voice_service.CHUNK_CHARS for p in pieces))
        self.assertEqual(" ".join(pieces), " ".join(sentences))

    def test_hindi_danda_splits(self) -> None:
        pieces = voice_service.split_for_streaming("यह पहला वाक्य है। " * 30)
        self.assertGreater(len(pieces), 1)

    def test_language_normalisation(self) -> None:
        self.assertEqual(voice_service.normalize_language("kn-IN"), "kn")
        self.assertIsNone(voice_service.normalize_language("english please!!"))
        self.assertIsNone(voice_service.normalize_language(None))


class TestSniffing(unittest.TestCase):
    def test_formats(self) -> None:
        self.assertEqual(voice_service.sniff_audio(WEBM)[0], "webm")
        self.assertEqual(voice_service.sniff_audio(b"OggS" + b"\0" * 20)[0], "ogg")
        self.assertEqual(voice_service.sniff_audio(b"\0\0\0\x20ftypM4A " + b"\0" * 20)[0], "mp4")
        with self.assertRaises(voice_service.VoiceError) as ctx:
            voice_service.sniff_audio(b"MZ" + b"\0" * 100)
        self.assertEqual(ctx.exception.status, 415)


class TestEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        reset_rate_limits()

    def test_routes_require_auth(self) -> None:
        for route in voice.router.routes:
            self.assertIn(require_user, dependency_calls(route), route.path)

    def test_transcribe_ok_and_language_hint(self) -> None:
        with fake_openai() as fake:
            out = voice.transcribe(upload(WEBM, "a.bin"), "kn-IN", USER)
        self.assertEqual(out.text, "hello world")
        self.assertEqual(fake.transcribe_kwargs["language"], "kn")
        self.assertEqual(fake.transcribe_kwargs["file"][0], "speech.webm")

    def test_rejects_non_audio_even_if_declared_audio(self) -> None:
        with fake_openai(), self.assertRaises(HTTPException) as ctx:
            voice.transcribe(upload(b"MZ" + b"\x00" * 3000), None, USER)
        self.assertEqual(ctx.exception.status_code, 415)

    def test_rejects_oversize_and_tiny(self) -> None:
        with fake_openai():
            big = WEBM + b"\x00" * (voice_service.MAX_AUDIO_BYTES + 10)
            with self.assertRaises(HTTPException) as ctx:
                voice.transcribe(upload(big), None, USER)
            self.assertEqual(ctx.exception.status_code, 413)
            with self.assertRaises(HTTPException) as ctx:
                voice.transcribe(upload(b"\x1a\x45\xdf\xa3"), None, USER)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_long_wav_rejected(self) -> None:
        # 16000 bytes/s * 200 s > 180 s cap
        wav = WAV_HEADER + b"\x00" * (16000 * 200 - len(WAV_HEADER) + 44)
        wav = wav[: 10 * 1024 * 1024] if len(wav) > 10 * 1024 * 1024 else wav
        with self.assertRaises(voice_service.VoiceError) as ctx:
            voice_service.validate_audio(wav)
        self.assertEqual(ctx.exception.status, 413)

    def test_speak_streams_in_order_and_strips_markdown(self) -> None:
        text = "**Tulsi** helps. [1] " + " ".join(f"Point {i} is noted." for i in range(40))
        with fake_openai() as fake:
            resp = voice.speak(voice.SpeakRequest(text=text, voice="nova", language="hi"), USER)
            content = body_of(resp)
        self.assertEqual(resp.media_type, "audio/mpeg")
        self.assertEqual(resp.headers["x-accel-buffering"], "no")
        inputs = [c["input"] for c in fake.calls]
        self.assertGreater(len(inputs), 1)
        self.assertTrue(inputs[0].startswith("Tulsi helps."))
        self.assertTrue(all("[1]" not in i and "**" not in i for i in inputs))
        self.assertEqual(content, b"".join(f"<{i}>".encode() for i in inputs))
        self.assertEqual(fake.calls[0]["voice"], "nova")
        self.assertIn("Hindi", fake.calls[0]["instructions"])

    def test_unknown_voice_falls_back(self) -> None:
        with fake_openai() as fake:
            body_of(voice.speak(voice.SpeakRequest(text="Hello there.", voice="../../x"), USER))
        self.assertIn(fake.calls[0]["voice"], voice_service.VOICES)

    def test_speak_validation(self) -> None:
        with self.assertRaises(ValidationError):
            voice.SpeakRequest(text="")
        with self.assertRaises(ValidationError):
            voice.SpeakRequest(text="x" * 4001)
        with fake_openai(), self.assertRaises(HTTPException) as ctx:
            voice.speak(voice.SpeakRequest(text="[1] ```code```"), USER)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_openai_failure_does_not_leak_details(self) -> None:
        from openai import OpenAIError

        class Boom:
            class audio:
                class transcriptions:
                    @staticmethod
                    def create(**kw):
                        raise OpenAIError("secret internal detail sk-123")

        with patch.object(voice_service, "get_openai_client", return_value=Boom), self.assertRaises(HTTPException) as ctx:
            voice.transcribe(upload(WEBM), None, USER)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertNotIn("sk-123", str(ctx.exception.detail))

    def test_missing_key_is_503(self) -> None:
        err = ValueError("OPENAI_API_KEY is not set")
        with patch.object(voice_service, "get_openai_client", side_effect=err), self.assertRaises(HTTPException) as ctx:
            voice.speak(voice.SpeakRequest(text="Hello."), USER)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("OPENAI_API_KEY", str(ctx.exception.detail))

    def test_rate_limit_dependency(self) -> None:
        dep_calls = [c for r in voice.router.routes for c in dependency_calls(r) if c.__name__ == "_dep"]
        self.assertEqual(len(dep_calls), 2)  # one rate limiter per endpoint
        limited = dep_calls[0]
        with patch("app.services.rate_limit.require_user"):
            for _ in range(20):
                limited(USER)
            with self.assertRaises(HTTPException) as ctx:
                limited(USER)
        self.assertEqual(ctx.exception.status_code, 429)


if __name__ == "__main__":
    unittest.main()
