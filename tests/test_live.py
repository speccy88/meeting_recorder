import queue
import threading
import wave
from uuid import uuid4

import pytest

from meeting_recorder.jobs import Jobs
from meeting_recorder.library import Library
from meeting_recorder.live import BufferedTranscriber, _run_live
from meeting_recorder.paths import Preferences, save_preferences
from meeting_recorder.recording import RATE


def _segment(library, meeting_id, track, start, frames, *, silent=False, partial=False):
    directory = library.media_dir(meeting_id) / track
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (f"{start:012d}.wav" + (".part" if partial else ""))
    channels = 1 if track == "mic" else 2
    sample = b"\x00\x00\x00" if silent else b"\x10\x80\x23"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, 3, RATE, 0, "NONE", "not compressed"))
        audio.writeframes(sample * frames * channels)
    return path


def _finish(library, meeting, provider, *, authorized=True):
    status = queue.Queue()
    finish, cancel = threading.Event(), threading.Event()
    finish.set()
    _run_live(
        str(library.data_dir),
        meeting,
        uuid4().hex,
        None,
        ("mic", "system"),
        authorized,
        finish,
        cancel,
        status,
        factory=lambda: provider,
    )
    return list(status.queue)


class SpeechStub:
    def __init__(self, effect=None):
        self.effect = effect
        self.calls = []
        self.closed = False

    def transcribe(self, path, model, *, languages):
        with wave.open(str(path), "rb") as audio:
            self.calls.append((audio.getnframes(), audio.getnchannels(), model, languages))
        if self.effect:
            self.effect()
        return {"text": "Relever le compteur EQ-170.", "language": "fr"}

    def close(self):
        self.closed = True


def test_final_buffers_preserve_time_and_retained_audio(tmp_path):
    library = Library(tmp_path)
    meeting = library.create_meeting("Energy")
    save_preferences(tmp_path, Preferences(offline=False))
    first = _segment(library, meeting, "mic", 0, RATE)
    _segment(library, meeting, "mic", RATE, RATE)
    _segment(library, meeting, "mic", 4 * RATE, RATE // 2)
    _segment(library, meeting, "system", 0, RATE, silent=True)
    _segment(library, meeting, "system", RATE, RATE, partial=True)

    provider = SpeechStub()
    updates = _finish(library, meeting, provider)
    assert [item[:2] for item in provider.calls] == [(2 * RATE, 1), (RATE // 2, 1)]
    assert provider.closed
    assert all(call[2:] == ("gpt-transcribe", ["en", "fr"]) for call in provider.calls)
    assert updates[-1]["state"] == "completed"
    revision = updates[-1]["revision_id"]
    assert revision
    assert [entry["start_ms"] for entry in library.segments(revision)] == [0, 4000]
    assert [entry["end_ms"] for entry in library.segments(revision)] == [2000, 4500]
    assert library.transcripts(meeting)[0]["settings"]["mode"] == "buffered_live"
    assert first.is_file()
    assert len(Jobs(tmp_path).usage()["entries"]) == 2


def test_authorization_offline_and_budget_precede_dispatch(tmp_path):
    library = Library(tmp_path)
    meeting = library.create_meeting("Private")
    _segment(library, meeting, "mic", 0, RATE)
    provider = SpeechStub()

    with pytest.raises(PermissionError):
        BufferedTranscriber(tmp_path, meeting).start()
    with pytest.raises(PermissionError):
        BufferedTranscriber(tmp_path, meeting, authorized=True).start()
    assert _finish(library, meeting, provider)[-1]["error"] == "Offline mode is enabled."

    save_preferences(tmp_path, Preferences(offline=False, monthly_budget_usd=0.000001))
    assert "confirm" in _finish(library, meeting, provider, authorized=False)[-1]["error"].lower()
    report = _finish(library, meeting, provider)[-1]
    assert report["state"] == "failed" and "budget" in report["error"]
    assert not provider.calls
    assert not library.transcripts(meeting)


def test_offline_switch_stops_later_chunks_and_saves_partial_result(tmp_path):
    library = Library(tmp_path)
    meeting = library.create_meeting("Switch offline")
    save_preferences(tmp_path, Preferences(offline=False))
    _segment(library, meeting, "mic", 0, RATE)
    _segment(library, meeting, "mic", 2 * RATE, RATE)
    provider = SpeechStub(lambda: save_preferences(tmp_path, Preferences(offline=True)))

    report = _finish(library, meeting, provider)[-1]
    assert report["state"] == "failed" and "Offline" in report["error"]
    assert len(provider.calls) == 1
    assert len(library.segments(report["revision_id"])) == 1
    assert library.transcripts(meeting)[0]["settings"]["complete"] is False


def test_spawned_caption_process_skips_silent_audio(tmp_path):
    library = Library(tmp_path)
    meeting = library.create_meeting("Silent recording")
    save_preferences(tmp_path, Preferences(offline=False))
    _segment(library, meeting, "mic", 0, RATE, silent=True)

    captions = BufferedTranscriber(tmp_path, meeting, tracks=("mic",), authorized=True)
    captions.start()
    captions.stop()
    report = captions.close(timeout=8)
    assert report["state"] == "completed", report
    assert not report["segments"] and not report["revision_id"]
    assert not Jobs(tmp_path).usage()["entries"]
