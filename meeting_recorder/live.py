"""Buffered cloud captions from completed recording segments in a separate process."""

from __future__ import annotations

import multiprocessing
import queue
import re
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .jobs import Cancelled, Jobs, _bill
from .library import Library, valid_id
from .paths import load_preferences
from .providers import OpenAIProvider, ProviderError, error_message, load_settings
from .recording import RATE, TRACK_CHANNELS

BUFFER_FRAMES = 6 * RATE
MAX_SEGMENT_FRAMES = 5 * RATE
MAX_WAIT_SECONDS = 5.0
SCAN_SECONDS = 0.3
FILENAMES = re.compile(r"([0-9]{12})\.wav")
_TERMINAL = {"completed", "failed", "cancelled"}
_LANGUAGES = ("en", "fr")


@dataclass(frozen=True, slots=True)
class _Segment:
    track: str
    path: Path
    start: int
    frames: int
    observed: float

    @property
    def end(self) -> int:
        return self.start + self.frames


def _scan(directory, tracks, seen, pending):
    for track in tracks:
        track_directory = directory / track
        if track_directory.is_symlink():
            continue
        for path in track_directory.glob("*.wav"):
            match = FILENAMES.fullmatch(path.name)
            if not match or path in seen or path.is_symlink() or not path.is_file():
                continue
            with wave.open(str(path), "rb") as clip:
                frames = clip.getnframes()
                if (
                    clip.getframerate() != RATE
                    or clip.getnchannels() != TRACK_CHANNELS[track]
                    or clip.getsampwidth() != 3
                    or not 0 < frames <= MAX_SEGMENT_FRAMES
                ):
                    raise ProviderError("A recorded track segment has an invalid audio format.")
            seen.add(path)
            pending[track].append(_Segment(track, path, int(match.group(1)), frames, time.monotonic()))
        pending[track].sort(key=lambda item: item.start)


def _next_batch(pending, *, drain: bool):
    ready = []
    for track, segments in pending.items():
        if not segments:
            continue
        first = segments[0]
        batch = [first]
        for following in segments[1:]:
            if following.start != batch[-1].end or batch[-1].end - first.start >= BUFFER_FRAMES:
                break
            batch.append(following)
        if (
            drain
            or len(batch) < len(segments)
            or batch[-1].end - first.start >= BUFFER_FRAMES
            or time.monotonic() - first.observed >= MAX_WAIT_SECONDS
        ):
            ready.append((first.start, track, batch))
    if not ready:
        return []
    _, track, chosen = min(ready, key=lambda item: item[:2])
    del pending[track][: len(chosen)]
    return chosen


def _write_audio(path: Path, batch: list[_Segment]) -> bool:
    channels = TRACK_CHANNELS[batch[0].track]
    nonzero = False
    with wave.open(str(path), "wb") as buffered:
        buffered.setparams((channels, 3, RATE, 0, "NONE", "not compressed"))
        for segment in batch:
            with wave.open(str(segment.path), "rb") as source:
                data = source.readframes(segment.frames)
            if len(data) != segment.frames * channels * 3:
                raise ProviderError("A recorded segment is incomplete.")
            nonzero = nonzero or any(data)
            buffered.writeframesraw(data)
    return nonzero


def _notify(status, **update):
    try:
        status.put_nowait(update)
    except queue.Full:
        # The finalized text remains in the library if the client stopped polling.
        pass


def _run_live(
    root: str,
    meeting_id: str,
    revision_id: str,
    model: str | None,
    tracks: tuple[str, ...],
    authorized: bool,
    finish,
    cancel,
    status,
    factory=OpenAIProvider,
):
    records = []
    state = "completed"
    error = ""
    client = None
    library = None
    completed_revision = ""

    def check_permission():
        if cancel.is_set():
            raise Cancelled()
        if not authorized:
            raise ProviderError("Confirm sharing this meeting's audio with OpenAI before starting captions.")
        if load_preferences(root_path).offline or load_settings(root_path).offline:
            raise ProviderError("Offline mode is enabled.")
        if library.get_meeting(meeting_id)["audio_deleted"]:
            raise Cancelled()

    try:
        root_path = Path(root)
        library = Library(root_path)
        check_permission()
        model = model or load_preferences(root_path).transcription_model
        jobs = Jobs(root_path)
        directory = library.media_dir(meeting_id)
        if directory.is_symlink():
            raise ProviderError("The recorded audio directory is unavailable.")
        seen = set()
        pending = {track: [] for track in tracks}
        _notify(status, state="running")
        with tempfile.TemporaryDirectory(prefix="meeting-recorder-caption-") as temporary:
            clip = Path(temporary) / "buffer.wav"
            while True:
                check_permission()
                _scan(directory, tracks, seen, pending)
                should_finish = finish.is_set()
                batch = _next_batch(pending, drain=should_finish)
                if not batch:
                    if should_finish:
                        break
                    cancel.wait(SCAN_SECONDS)
                    continue
                if not _write_audio(clip, batch):
                    continue
                check_permission()
                if client is None:
                    client = factory()
                first, final = batch[0], batch[-1]
                estimate = {"seconds": (final.end - first.start) / RATE}

                def request(client=client, estimate=estimate):
                    check_permission()
                    return client.transcribe(clip, model, languages=list(_LANGUAGES)), estimate

                reply = _bill(jobs, None, "transcribe", model, estimate, request)
                text = str(reply.get("text") or "").strip()
                if text:
                    record = {
                        "start_ms": first.start * 1000 // RATE,
                        "end_ms": final.end * 1000 // RATE,
                        "track": first.track,
                        "text": text,
                        "language": reply.get("language"),
                    }
                    records.append(record)
                    _notify(status, segment=record)
    except Cancelled:
        state = "cancelled"
    except Exception as failure:  # noqa: BLE001 - Worker failures stay isolated from the recorder.
        state, error = "failed", error_message(failure)
    finally:
        try:
            if records:
                library.get_meeting(meeting_id)
                records.sort(key=lambda record: (record["start_ms"], record["track"]))
                completed_revision = library.add_transcript(
                    meeting_id,
                    records,
                    model=model,
                    revision_id=revision_id,
                    settings={
                        "provider": "openai",
                        "mode": "buffered_live",
                        "complete": state == "completed",
                        "languages": list(_LANGUAGES),
                        "timestamp_precision": "coarse",
                    },
                )
        except KeyError:
            # Meeting deletion invalidates this run.
            state = "cancelled"
        except Exception as failure:  # noqa: BLE001 - Worker failures stay isolated from the recorder.
            state, error = "failed", error_message(failure)
        finally:
            _notify(status, state=state, error=error, revision_id=completed_revision)
            if client is not None:
                client.close()


class BufferedTranscriber:
    """Supervise optional live transcription independently from the active recorder."""

    def __init__(
        self,
        data_dir: str | Path,
        meeting_id: str,
        *,
        model: str | None = None,
        tracks: tuple[str, ...] = ("mic", "system"),
        authorized: bool = False,
    ):
        if not valid_id(meeting_id):
            raise ValueError("Choose a valid meeting identifier.")
        if not tracks or any(track not in TRACK_CHANNELS for track in tracks):
            raise ValueError("Choose a microphone or system track to transcribe.")
        self.root = Path(data_dir).resolve()
        self.meeting_id = meeting_id
        self.model = model
        self.tracks = tuple(dict.fromkeys(tracks))
        self.authorized = authorized
        self._revision_id = uuid4().hex
        self._process = None
        self._finish = None
        self._cancel = None
        self._status = None
        self._segments = []
        self._state = {"state": "idle", "error": "", "revision_id": ""}

    def start(self) -> None:
        if self._state["state"] != "idle":
            raise RuntimeError("This caption session has already been started.")
        if not self.authorized:
            raise PermissionError(
                "Confirm sharing this meeting's audio with OpenAI before starting captions."
            )
        if load_preferences(self.root).offline or load_settings(self.root).offline:
            raise PermissionError("Turn off offline mode before starting cloud captions.")
        context = multiprocessing.get_context("spawn")
        self._finish, self._cancel = context.Event(), context.Event()
        self._status = context.Queue(maxsize=128)
        self._process = context.Process(
            target=_run_live,
            args=(
                str(self.root),
                self.meeting_id,
                self._revision_id,
                self.model,
                self.tracks,
                self.authorized,
                self._finish,
                self._cancel,
                self._status,
            ),
            name="Meeting Recorder buffered captions",
            daemon=True,
        )
        self._process.start()
        self._state["state"] = "running"

    def poll(self) -> dict:
        if self._status is not None:
            while True:
                try:
                    update = self._status.get_nowait()
                except queue.Empty:
                    break
                if "segment" in update:
                    self._segments.append(update["segment"])
                elif update["state"] != "running" or self._state["state"] != "finishing":
                    self._state.update(update)
        if (
            self._process is not None
            and not self._process.is_alive()
            and self._state["state"] not in _TERMINAL
        ):
            revision = self._restore_result()
            self._state.update(
                state="completed" if revision else "failed",
                revision_id=self._revision_id if revision else "",
                error="" if revision else "The buffered captions worker stopped unexpectedly.",
            )
        return {**self._state, "segments": list(self._segments)}

    def _restore_result(self) -> list[dict]:
        found = Library(self.root).segments(self._revision_id)
        if found:
            self._segments = found
        return found

    def stop(self) -> None:
        """Ask the process to consume the final segments after the recorder stops."""
        if self._finish is not None and self._state["state"] == "running":
            self._finish.set()
            self._state["state"] = "finishing"

    def cancel(self) -> None:
        """Prevent the next upload and preserve any text already received."""
        if self._cancel is not None:
            self._cancel.set()

    def close(self, timeout: float = 2.0) -> dict:
        if self._process is None:
            return self.poll()
        self.stop()
        until = time.monotonic() + max(0.0, timeout)
        while self._process.is_alive() and time.monotonic() < until:
            self.poll()
            self._process.join(min(0.1, max(0.0, until - time.monotonic())))
        if self._process.is_alive():
            self.cancel()
            self._process.join(0.3)
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(1)
        result = self.poll()
        self._status.close()
        self._status.join_thread()
        self._process.close()
        self._process = self._status = self._finish = self._cancel = None
        return result
