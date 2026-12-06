"""Translate retained audio through a duration-bounded Realtime session."""

from __future__ import annotations

import asyncio
import os
import tempfile
import wave
from pathlib import Path

from .jobs import Jobs
from .library import Library
from .media import ffmpeg_path, playback_path
from .paths import load_preferences
from .providers import ProviderError, load_settings
from .realtime import FRAME_BYTES, MODEL, SAMPLE_RATE, USD_PER_MINUTE, translate_pcm


async def translate_recording(
    root: Path, meeting_id: str, *, language: str, limit: float = 60.0,
    authorized: bool = False, output: Path | None = None,
) -> dict:
    library = Library(root)

    def allowed():
        if not authorized or load_preferences(root).offline or load_settings(root).offline:
            return False
        try:
            return not library.get_meeting(meeting_id)["audio_deleted"]
        except KeyError:
            return False

    if not allowed():
        raise ProviderError("Authorize OpenAI translation of the selected meeting and disable Offline mode.")
    if not 0 < limit <= 14_400:
        raise ValueError("Choose a translation duration between zero and four hours.")
    if output is not None:
        output = output.resolve()
        if output.suffix.lower() != ".wav" or output.is_relative_to(library.media_dir(meeting_id)):
            raise ValueError("Choose a WAV destination outside the retained recording directory.")
    source = await asyncio.to_thread(playback_path, library.media_dir(meeting_id))
    jobs = Jobs(root)
    reservation = jobs.reserve(None, "translation", MODEL, {"seconds": limit}, limit * USD_PER_MINUTE / 60)
    process = None
    audio_file = None
    temporary = None
    transcript = []

    async def frames():
        interval = FRAME_BYTES / (SAMPLE_RATE * 2)
        while True:
            try:
                data = await process.stdout.readexactly(FRAME_BYTES)
            except asyncio.IncompleteReadError as error:
                if error.partial:
                    yield error.partial
                break
            yield data
            await asyncio.sleep(interval)

    async def receive(chunk):
        if chunk.kind == "translated_text":
            transcript.append(str(chunk.delta))
        elif audio_file is not None and chunk.kind == "audio" and isinstance(chunk.delta, bytes):
            audio_file.writeframesraw(chunk.delta)

    try:
        if output is not None:
            with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".wav", delete=False) as stream:
                temporary = Path(stream.name)
            audio_file = wave.open(str(temporary), "wb")  # noqa: SIM115 - closed before atomic publication.
            audio_file.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        process = await asyncio.create_subprocess_exec(
            ffmpeg_path(), "-nostdin", "-loglevel", "error", "-i", str(source), "-t", str(limit),
            "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        usage = await translate_pcm(
            frames(), language=language, authorized=allowed, on_chunk=receive, max_audio_seconds=limit
        )
        if process.returncode not in (None, 0) or usage.seconds_sent == 0:
            raise RuntimeError("No audio frames could be read for translation.")
        if audio_file is not None:
            audio_file.close()
            audio_file = None
            os.replace(temporary, output)
        jobs.settle(reservation, {"seconds": usage.seconds_sent}, usage.estimated_usd)
        return {"language": language, "text": "".join(transcript).strip(),
                "seconds_sent": usage.seconds_sent, "estimated_usd": usage.estimated_usd}
    except BaseException:
        jobs.settle(reservation, {}, None, failed=True)
        raise
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
        if audio_file is not None:
            audio_file.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
