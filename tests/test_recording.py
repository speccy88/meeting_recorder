from __future__ import annotations

import json
import os
import shutil
import sys
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from meeting_recorder import media, recording


def test_compensates_three_hours_of_opposing_device_clock_drift():
    seconds = 3 * 3600
    frames = recording.RATE // 10
    payload = b"\0" * (frames * 4)
    clocks = [recording._Clock(), recording._Clock()]
    worst_alignment = 0
    for packet in range(seconds * 10):
        position = packet * frames
        output_positions = []
        for clock, ppm in zip(clocks, (-100, 100), strict=True):
            frame = recording.Frame("mic", 0, position, recording.RATE, 1, payload)
            offset = round(position * (1 + ppm / 1_000_000))
            actual, _, gap = clock.align(frame, offset)
            assert not gap
            output_positions.append(actual - offset)
        worst_alignment = max(worst_alignment, abs(output_positions[0] - output_positions[1]))
    assert worst_alignment / recording.RATE <= 0.020


def test_gap_recovery_keeps_completed_audio_and_rebuilds_timeline(tmp_path):
    mic = recording._TrackWriter(tmp_path / "mic", 1)
    system = recording._TrackWriter(tmp_path / "system", 2)
    mic.place(480, np.full((480, 1), 0.25))
    mic.place(1440, np.full((480, 1), -0.25))
    mic.close_segment()
    system.place(0, np.full((1920, 2), 0.125))
    system.close_segment()
    (tmp_path / "mic" / "000000001920.wav.part").write_bytes(b"incomplete")
    recording._write_json(tmp_path / "capture.json", {
        "type": "capture", "state": "recording", "duration_frames": 2200, "events": [],
    })
    manifest = recording.recover_recording(tmp_path)
    assert manifest["state"] == "recovered"
    assert manifest["duration_frames"] == 1920
    assert not list(tmp_path.rglob("*.part"))
    assert media.duration_ms(tmp_path) == 40
    with wave.open(str(media.audio_inputs(tmp_path, tmp_path / "render")[0]), "rb") as track:
        samples = track.readframes(1920)
    assert samples[:480 * 3] == bytes(480 * 3)
    assert samples[480 * 3:960 * 3] != bytes(480 * 3)
    assert samples[960 * 3:1440 * 3] == bytes(480 * 3)
    assert samples[1440 * 3:] != bytes(480 * 3)
    assert recording.recover_recording(tmp_path) == manifest


def test_recovery_leaves_a_live_owner_alone_and_detects_pid_reuse(tmp_path, monkeypatch):
    writer = recording._TrackWriter(tmp_path / "mic", 1)
    writer.place(0, np.full((480, 1), 0.25))
    writer.close_segment()
    partial = tmp_path / "mic" / "000000000480.wav.part"
    partial.write_bytes(b"active writer")
    manifest = tmp_path / "capture.json"
    state = {
        "type": "capture", "state": "recording", "duration_frames": 123, "events": [],
        "owner_pid": os.getpid(), "owner_origin": "original-device:creation-timestamp",
    }
    monkeypatch.setattr(recording, "_owner_identity", lambda _: (True, state["owner_origin"]))
    recording._write_json(manifest, state)
    assert recording.recover_recording(tmp_path) == state
    assert partial.is_file()
    monkeypatch.setattr(recording, "_owner_identity", lambda _: (True, "device:reused-pid"))
    recovered = recording.recover_recording(tmp_path)
    assert recovered["state"] == "recovered"
    assert recovered["duration_frames"] == 480
    assert recovered["owner_pid"] is None
    assert not partial.exists()


def _recording_session(helper: Path) -> None:
    helper.write_text(
        """#!/usr/bin/env python3
import json
import struct
import sys
import time
if sys.argv[1] == '--list':
    print(json.dumps({'microphones':[{'id':'default','name':'Synthetic mic'}],
                      'system':[{'id':'all','name':'Synthetic system'}], 'active_apps':[]}))
    sys.exit()
import os
if trace := os.environ.get("MEETING_RECORDER_TEST_AUDIO_TRACE"):
    with open(trace, "a", encoding="utf-8") as log:
        print(json.dumps(sys.argv[1:]), file=log)
channels = 1 if sys.argv[1] == '--microphone' else 2
payload = struct.pack('<f', 0.375) * 480 * channels
position = 0
start = time.monotonic_ns()
while True:
    host = start + position * 1000000000 // 48000
    time.sleep(max(0, (host - time.monotonic_ns()) / 1000000000))
    output = sys.stdout.buffer
    output.write(struct.pack('<IIIIQQ', 480, 48000, channels, 0, host, position))
    output.write(payload)
    output.flush()
    position += 480
"""
    )
    helper.chmod(0o700)


def _wait_for(recorder, check):
    deadline = time.monotonic() + 8
    latest = None
    while time.monotonic() < deadline:
        latest = recorder.poll()
        if check(latest):
            return latest
        time.sleep(0.025)
    pytest.fail(f"Recording status did not arrive: {latest}")


@pytest.mark.skipif(sys.platform == "win32", reason="The synthetic capture executable uses a POSIX shebang.")
@pytest.mark.parametrize(("microphone", "system", "track", "arguments"), [
    ("usb:fixture serial 1", "off", "mic", ["--microphone", "usb:fixture serial 1"]),
    ("off", "process:42:1234", "system", ["--system", "process:42:1234"]),
])
def test_single_source_opens_only_the_selected_lane(tmp_path, monkeypatch, microphone, system, track, arguments):
    helper = tmp_path / "audio-helper"
    trace = tmp_path / "capture-arguments.jsonl"
    _recording_session(helper)
    monkeypatch.setenv("MEETING_RECORDER_AUDIO_HELPER", str(helper))
    monkeypatch.setenv("MEETING_RECORDER_TEST_AUDIO_TRACE", str(trace))
    directory = tmp_path / "recordings" / "meeting"
    capture = recording.Recorder(directory, microphone=microphone, system=system)
    try:
        capture.start()
        opened = _wait_for(capture, lambda value: value["levels"].get(track, {}).get("present"))
        disabled = "system" if track == "mic" else "mic"
        assert not opened["levels"][disabled]["present"]
        assert capture.stop()["state"] == "stopped"
    finally:
        capture.close()
    assert [json.loads(line) for line in trace.read_text().splitlines()] == [arguments]
    assert not (directory / disabled).exists()
    assert [path.stem for path in media.audio_inputs(directory)] == [track]


def test_pipewire_lists_available_input_types_and_preserves_device_scope(monkeypatch):
    physical = {"media.class": "Audio/Source", "node.name": "usb-mic", "node.description": "USB microphone"}
    virtual = {"media.class": "Audio/Source/Virtual", "node.name": "virtual-mic", "node.description": "Virtual"}
    sink = {"media.class": "Audio/Sink", "node.name": "speaker"}
    stream = {"media.class": "Stream/Output/Audio", "object.serial": 42, "node.name": "application"}
    defaults = {"default.audio.source": "usb-mic", "default.audio.sink": "speaker"}
    monkeypatch.setattr(recording.shutil, "which", lambda name: name)
    monkeypatch.setattr(recording, "_pipewire_graph", lambda: ([physical, virtual, sink, stream], defaults))
    assert [row["id"] for row in recording._linux_devices()["microphones"]] == [
        "default", "pw-source:usb-mic", "pw-source:virtual-mic",
    ]
    assert recording._pipewire_target("mic", "default") == ("usb-mic", False)
    assert recording._pipewire_target("mic", "pw-source:virtual-mic") == ("virtual-mic", False)
    assert recording._pipewire_target("system", "all") == ("speaker", True)
    assert recording._pipewire_target("system", "pw-stream:42") == ("42", False)
    with pytest.raises(RuntimeError, match="does not match"):
        recording._pipewire_target("mic", "pw-sink:speaker")
    with pytest.raises(RuntimeError, match="disappeared"):
        recording._pipewire_target("mic", "pw-source:disconnected")


@pytest.mark.skipif(sys.platform == "win32", reason="The synthetic capture executable uses a POSIX shebang.")
def test_capture_worker_pause_resume_and_mix(tmp_path, monkeypatch):
    helper = tmp_path / "audio-helper"
    _recording_session(helper)
    monkeypatch.setenv("MEETING_RECORDER_AUDIO_HELPER", str(helper))
    assert recording.devices()["microphones"][0]["name"] == "Synthetic mic"
    directory = tmp_path / "recordings" / "meeting"
    capture = recording.Recorder(directory)
    try:
        capture.start()
        first = _wait_for(
            capture, lambda value: all(
                value["levels"].get(track, {}).get("present") for track in recording.TRACK_CHANNELS
            ),
        )
        assert first["levels"]["mic"]["peak"] > 0.35
        capture.pause()
        pause = _wait_for(capture, lambda value: value["state"] == "paused")
        time.sleep(0.3)
        during_pause = capture.poll()
        assert during_pause["elapsed_ms"] == pause["elapsed_ms"]
        capture.resume()
        after = _wait_for(
            capture, lambda value: value["state"] == "recording"
            and value["elapsed_ms"] > pause["elapsed_ms"] + 100,
        )
        assert after["elapsed_ms"] < pause["elapsed_ms"] + 600
        assert capture.stop()["state"] == "stopped"
    finally:
        capture.close()
    paths = media.audio_inputs(directory)
    assert [path.stem for path in paths] == ["mic", "system"]
    with wave.open(str(paths[0]), "rb") as mic, wave.open(str(paths[1]), "rb") as system:
        assert mic.getnframes() == system.getnframes()
        assert mic.getnchannels() == 1
        assert system.getnchannels() == 2
    if shutil.which("ffmpeg"):
        assert media.playback_path(directory).stat().st_size > 100
        assert media.export_audio(directory, tmp_path / "meeting.flac").stat().st_size > 100
    media.clear_cache(directory)
    assert not any((tmp_path / "cache" / "audio").glob("meeting/*"))


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="FFprobe is required for audio import.")
def test_import_keeps_original_and_derivatives_outside_media_directory(tmp_path):
    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as output:
        output.setparams((1, 2, recording.RATE, 0, "NONE", "not compressed"))
        output.writeframes(b"\0" * 4800 * 2)
    directory = tmp_path / "recordings" / "meeting"
    info = media.import_recording(source, directory)
    assert info["duration_ms"] == 100
    assert media.audio_inputs(directory) == [directory / "input" / "source.wav"]
    assert media.playback_path(directory).read_bytes() == source.read_bytes()
    manifest = json.loads((directory / "capture.json").read_text())
    assert manifest["type"] == "import" and manifest["state"] == "stopped"
