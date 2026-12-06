import asyncio
import base64
from types import SimpleNamespace

import pytest

from meeting_recorder.realtime import FRAME_BYTES, MODEL, TranslationError, translate_pcm


class FakeTranslationSocket:
    def __init__(self, *, acknowledge=True, malformed=False):
        self.messages = []
        self.events = asyncio.Queue()
        self.events.put_nowait({"type": "session.created"})
        self.opened = False
        self.closed = False
        self.acknowledge = acknowledge
        self.malformed = malformed

    async def __aenter__(self):
        self.opened = True
        return self

    async def __aexit__(self, *_error):
        self.closed = True

    async def send(self, message):
        self.messages.append(message)
        match message["type"]:
            case "session.update":
                if self.acknowledge:
                    await self.events.put({"type": "session.updated", "session": message["session"]})
                else:
                    await self.events.put({"type": "error", "error": {"message": "redacted private detail"}})
            case "session.input_audio_buffer.append":
                await self.events.put({"type": "session.output_audio.delta",
                                       "delta": "bad!" if self.malformed else "AAABAA==", "elapsed_ms": 200})
                await self.events.put({"type": "session.output_transcript.delta", "delta": " bon", "elapsed_ms": 200})
                await self.events.put({"type": "session.output_transcript.delta", "delta": "jour", "elapsed_ms": 200})
            case "session.close":
                await self.events.put({"type": "session.input_transcript.delta", "delta": " hello"})
                await self.events.put({"type": "session.closed"})

    async def recv(self):
        return await self.events.get()

    def connect(self, **kwargs):
        assert kwargs["model"] == MODEL
        assert kwargs["max_retries"] == 0
        return self

    def sdk(self):
        return SimpleNamespace(realtime=SimpleNamespace(translations=self))


def test_translates_concurrently_and_flushes_partial_frame():
    async def scenario():
        socket = FakeTranslationSocket()
        ready = asyncio.Event()
        chunks = []

        async def source():
            yield bytes(FRAME_BYTES // 2)
            yield bytes(FRAME_BYTES // 2)
            # Demand that the receiver process an output before the sender supplies more input.
            await asyncio.wait_for(ready.wait(), timeout=1)
            yield b"\x00\x01" * 81

        async def on_chunk(chunk):
            chunks.append(chunk)
            ready.set()

        result = await translate_pcm(source(), language="fr", authorized=lambda: True,
                                     on_chunk=on_chunk, max_audio_seconds=3, source_text=True,
                                     client=socket.sdk())
        assert socket.opened and socket.closed
        assert socket.messages[0] == {
            "type": "session.update",
            "session": {"audio": {
                "output": {"language": "fr"}, "input": {"transcription": {"model": "gpt-realtime-whisper"}},
            }},
        }
        assert socket.messages[-1] == {"type": "session.close"}
        frames = [base64.b64decode(message["audio"]) for message in socket.messages if "audio" in message]
        assert frames == [bytes(FRAME_BYTES), b"\x00\x01" * 81]
        assert result.seconds_sent == (4800 + 81) / 24000
        assert not result.audio_limit_reached
        assert chunks[0].delta == b"\x00\x00\x01\x00"
        assert "".join(chunk.delta for chunk in chunks if chunk.kind == "translated_text") == " bonjour bonjour"
        assert chunks[-1].kind == "source_text"

    asyncio.run(scenario())


def test_live_translation_budget_and_initial_authorization():
    async def scenario():
        async def source():
            yield bytes(3 * FRAME_BYTES)

        async def sink(_chunk):
            pass

        blocked = FakeTranslationSocket()
        with pytest.raises(TranslationError, match="permission"):
            await translate_pcm(source(), language="fr", authorized=lambda: False,
                                on_chunk=sink, max_audio_seconds=1, client=blocked.sdk())
        assert not blocked.opened
        accepted = FakeTranslationSocket()
        result = await translate_pcm(source(), language="fr", authorized=lambda: True,
                                     on_chunk=sink, max_audio_seconds=0.25, client=accepted.sdk())
        sent = sum(len(base64.b64decode(frame["audio"])) for frame in accepted.messages if "audio" in frame)
        assert sent == 12_000
        assert result.audio_limit_reached
        assert result.estimated_usd == pytest.approx(0.25 * 0.034 / 60)

    asyncio.run(scenario())


def test_consent_revocation_stops_next_frame_and_closes_transport():
    async def scenario():
        socket = FakeTranslationSocket()
        allowed = True
        received = asyncio.Event()

        async def source():
            yield bytes(FRAME_BYTES)
            await asyncio.wait_for(received.wait(), 1)
            yield bytes(FRAME_BYTES)

        async def sink(_chunk):
            nonlocal allowed
            allowed = False
            received.set()

        with pytest.raises(TranslationError, match="permission"):
            await translate_pcm(source(), language="en", authorized=lambda: allowed,
                                on_chunk=sink, max_audio_seconds=3, client=socket.sdk())
        assert len([message for message in socket.messages if "audio" in message]) == 1
        assert socket.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("acknowledge,malformed,expected", [
    (False, False, "rejected"),
    (True, True, "malformed"),
])
def test_does_not_expose_wire_errors(acknowledge, malformed, expected):
    async def scenario():
        socket = FakeTranslationSocket(acknowledge=acknowledge, malformed=malformed)

        async def source():
            yield bytes(FRAME_BYTES)

        async def sink(_chunk):
            pass

        with pytest.raises(TranslationError, match=expected) as captured:
            await translate_pcm(source(), language="en", authorized=lambda: True,
                                on_chunk=sink, max_audio_seconds=1, client=socket.sdk())
        assert "redacted private detail" not in str(captured.value)
        assert socket.closed

    asyncio.run(scenario())
