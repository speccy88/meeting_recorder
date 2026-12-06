"""Opt-in OpenAI speech translation for a continuous 24 kHz PCM16 mono source."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import ssl
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from .providers import OPENAI_ACCOUNT, ProviderError, read_credential

MODEL = "gpt-realtime-translate"
SAMPLE_RATE = 24_000
FRAME_BYTES = SAMPLE_RATE * 2 // 5
USD_PER_MINUTE = 0.034
_TIMEOUT = 10

_KIND_BY_EVENT = {
    "session.output_audio.delta": "audio",
    "session.output_transcript.delta": "translated_text",
    "session.input_transcript.delta": "source_text",
}


@dataclass(frozen=True)
class TranslationChunk:
    kind: Literal["audio", "translated_text", "source_text"]
    delta: bytes | str
    elapsed_ms: int | None = None


@dataclass(frozen=True)
class TranslationUsage:
    seconds_sent: float
    estimated_usd: float
    audio_limit_reached: bool


class TranslationError(ProviderError):
    """A provider failure with enough context to act, without stream content."""


def _require_access(authorized: Callable[[], bool]) -> None:
    if not authorized():
        raise TranslationError("Live translation requires online mode and permission to send the selected audio.")


def _wire(event) -> dict:
    if hasattr(event, "model_dump"):
        event = event.model_dump()
    if isinstance(event, (str, bytes)):
        try:
            event = json.loads(event)
        except (UnicodeError, ValueError):
            raise TranslationError("The translation provider returned an invalid event.") from None
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise TranslationError("The translation provider returned an invalid event.")
    if event["type"] == "error":
        raise TranslationError("The translation provider rejected the session or audio.")
    return event


def _chunk(event: dict) -> TranslationChunk | None:
    kind = _KIND_BY_EVENT.get(event["type"])
    if kind is None:
        return None
    data = event.get("delta")
    if not isinstance(data, str):
        raise TranslationError("The translation provider returned an invalid delta.")
    elapsed = event.get("elapsed_ms")
    if elapsed is not None and (type(elapsed) is not int or elapsed < 0):
        raise TranslationError("The translation provider returned an invalid stream offset.")
    if kind != "audio":
        return TranslationChunk(kind, data, elapsed)
    if any(event.get(key) not in (None, value) for key, value in (
        ("sample_rate", SAMPLE_RATE), ("channels", 1), ("format", "pcm16")
    )):
        raise TranslationError("The translation provider returned an unsupported audio format.")
    try:
        decoded = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        raise TranslationError("The translation provider returned malformed audio.") from None
    if len(decoded) % 2:
        raise TranslationError("The translation provider returned an incomplete audio sample.")
    return TranslationChunk("audio", decoded, elapsed)


async def _configure(connection, language: str, authorized: Callable[[], bool], source_text: bool) -> None:
    async with asyncio.timeout(_TIMEOUT):
        _require_access(authorized)
        opened = _wire(await connection.recv())
        if opened["type"] != "session.created":
            raise TranslationError("The translation provider did not initialize the session.")
        audio = {"output": {"language": language}}
        if source_text:
            audio["input"] = {"transcription": {"model": "gpt-realtime-whisper"}}
        _require_access(authorized)
        await connection.send({"type": "session.update", "session": {"audio": audio}})
        _require_access(authorized)
        updated = _wire(await connection.recv())
        if updated["type"] != "session.updated":
            raise TranslationError("The translation provider did not acknowledge the requested language.")
        output = (updated.get("session") or {}).get("audio", {}).get("output", {})
        if output.get("language") != language:
            raise TranslationError("The translation provider did not select the requested output language.")


async def _pump(connection, source, language, authorized, on_chunk, byte_limit, source_text):
    await _configure(connection, language, authorized, source_text)
    sending_close = asyncio.Event()
    sent = 0

    async def send_pcm(frame):
        nonlocal sent
        _require_access(authorized)
        async with asyncio.timeout(_TIMEOUT):
            await connection.send({
                "type": "session.input_audio_buffer.append",
                "audio": base64.b64encode(frame).decode("ascii"),
            })
        sent += len(frame)

    async def sender():
        pending = bytearray()
        async for data in source:
            _require_access(authorized)
            if not isinstance(data, bytes) or len(data) % 2:
                raise TranslationError("Supply raw PCM16 little-endian mono audio at 24 kHz.")
            remaining = byte_limit - sent - len(pending)
            pending.extend(data[:remaining])
            while len(pending) >= FRAME_BYTES:
                await send_pcm(pending[:FRAME_BYTES])
                del pending[:FRAME_BYTES]
            if sent + len(pending) >= byte_limit:
                break
        if pending:
            await send_pcm(pending)
        _require_access(authorized)
        sending_close.set()
        async with asyncio.timeout(_TIMEOUT):
            await connection.send({"type": "session.close"})

    async def receiver():
        while True:
            _require_access(authorized)
            try:
                async with asyncio.timeout(1):
                    received = await connection.recv()
            except TimeoutError:
                # The WebSocket receive supports cancellation without losing a message.
                continue
            event = _wire(received)
            if event["type"] == "session.closed":
                if not sending_close.is_set():
                    raise TranslationError("The provider closed the translation stream early.")
                return
            if (chunk := _chunk(event)) is not None:
                await on_chunk(chunk)

    sending = asyncio.create_task(sender())
    receiving = asyncio.create_task(receiver())
    try:
        completed, _ = await asyncio.wait({sending, receiving}, return_when=asyncio.FIRST_COMPLETED)
        if receiving in completed:
            await receiving
            await sending
        else:
            await sending
            async with asyncio.timeout(_TIMEOUT):
                await receiving
    finally:
        sending.cancel()
        receiving.cancel()
        await asyncio.gather(sending, receiving, return_exceptions=True)
    seconds = sent / (SAMPLE_RATE * 2)
    return TranslationUsage(seconds, seconds * USD_PER_MINUTE / 60, sent >= byte_limit)


async def translate_pcm(
    source: AsyncIterable[bytes],
    *,
    language: str,
    authorized: Callable[[], bool],
    on_chunk: Callable[[TranslationChunk], Awaitable[None]],
    max_audio_seconds: float,
    source_text: bool = False,
    client=None,
) -> TranslationUsage:
    """Translate one selected track, streaming deltas to the caller without storing them.

    Callers grant consent through a live permission check and set a duration ceiling.
    Provide an async source of 24 kHz PCM16 LE mono frames paced at capture rate,
    including silence. Caller-owned SDK clients are left open for dependency injection.
    """
    _require_access(authorized)
    if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}", language):
        raise TranslationError("Choose a supported lowercase output language code.")
    if type(max_audio_seconds) not in {int, float} or not 0 < max_audio_seconds <= 4 * 3600:
        raise TranslationError("Set a positive audio limit of up to four hours for the translation session.")
    byte_limit = int(max_audio_seconds * SAMPLE_RATE) * 2
    if byte_limit == 0:
        raise TranslationError("The audio limit must permit at least one PCM sample.")

    async def run(sdk):
        import certifi

        trust = ssl.create_default_context()
        trust.load_verify_locations(certifi.where())
        connect = sdk.realtime.translations.connect(
            model=MODEL,
            max_retries=0,
            websocket_connection_options={
                "open_timeout": _TIMEOUT, "close_timeout": 3, "max_size": 1_048_576, "max_queue": 16,
                "ssl": trust, "proxy": None,
            },
        )
        async with connect as connection:
            return await _pump(connection, source, language, authorized, on_chunk, byte_limit, source_text)

    try:
        if client is not None:
            return await run(client)
        from importlib.util import find_spec

        from openai import AsyncOpenAI

        if find_spec("websockets") is None:
            raise TranslationError("Install the optional OpenAI Realtime dependencies before translating.")
        _require_access(authorized)
        async with AsyncOpenAI(
            api_key=read_credential(OPENAI_ACCOUNT), base_url="https://api.openai.com/v1", max_retries=0,
        ) as sdk:
            return await run(sdk)
    except ProviderError:
        raise
    except TimeoutError:
        raise TranslationError("The live translation connection timed out.") from None
    except Exception:  # noqa: BLE001 - WebSocket exceptions can contain private headers and stream content.
        raise TranslationError("The live translation connection ended unexpectedly.") from None
