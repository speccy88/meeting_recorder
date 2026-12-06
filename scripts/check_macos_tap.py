"""Measure macOS per-process capture against two quiet, synthetic tones."""

from __future__ import annotations

import argparse
import array
import json
import math
import os
import select
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

RATE = 48_000
SELECTED_TONE = 523
EXCLUDED_TONE = 997
HEADER = struct.Struct("<IIIIQQ")


def write_tone(path: Path, frequency: int) -> None:
    signal = array.array("h", (
        int(3_500 * math.sin(index * math.tau * frequency / RATE)) for index in range(RATE * 6)
    ))
    with wave.open(str(path), "wb") as target:
        target.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        target.writeframes(signal.tobytes())


def terminate(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def selected_source(helper: Path, selected: int, excluded: int) -> str:
    for _ in range(20):
        devices = json.loads(subprocess.check_output([helper, "--list"], timeout=3))
        processes = {item["id"].rsplit(":", 1)[-1]: item["id"] for item in devices["system"]
                     if item["id"].startswith("process:")}
        if str(selected) in processes and str(excluded) in processes:
            return processes[str(selected)]
        time.sleep(0.1)
    raise RuntimeError("Core Audio did not list both synthetic players.")


def read_exact(stream, size: int, deadline: float) -> bytes:
    buffer = bytearray()
    while len(buffer) < size:
        timeout = deadline - time.monotonic()
        if timeout <= 0 or not select.select([stream], [], [], timeout)[0]:
            break
        if not (fragment := os.read(stream.fileno(), size - len(buffer))):
            break
        buffer.extend(fragment)
    return bytes(buffer)


def collect(helper: Path, source: str) -> tuple[array.array, int | None]:
    samples = array.array("f")
    first_frame_age_ms = None
    with tempfile.TemporaryFile() as diagnostics:
        recorder = subprocess.Popen(
            [helper, "--system", source], stdout=subprocess.PIPE, stderr=diagnostics,
            env={**os.environ, "MEETING_RECORDER_AUDIO_DIAGNOSTICS": "1"},
        )
        try:
            deadline = time.monotonic() + 4
            while len(samples) < RATE:
                header = read_exact(recorder.stdout, HEADER.size, deadline)
                if len(header) != HEADER.size:
                    break
                frames, rate, channels, _, timestamp, _ = HEADER.unpack(header)
                if not 0 < frames <= 8192 or rate != RATE or channels != 2:
                    raise RuntimeError(f"Unexpected audio format: {frames} frames, {rate} Hz, {channels} channels.")
                payload = read_exact(recorder.stdout, frames * channels * 4, deadline)
                if len(payload) != frames * channels * 4:
                    break
                if first_frame_age_ms is None:
                    first_frame_age_ms = (time.monotonic_ns() - timestamp) // 1_000_000
                block = array.array("f")
                block.frombytes(payload)
                samples.extend(block[::channels])
        finally:
            terminate(recorder)
            recorder.stdout.close()
            diagnostics.seek(0)
            print(diagnostics.read().decode(errors="replace").strip(), file=sys.stderr)
    return samples, first_frame_age_ms


def tone_magnitude(samples: array.array, frequency: int) -> float:
    angle = math.tau * frequency / RATE
    return math.hypot(
        sum(sample * math.cos(index * angle) for index, sample in enumerate(samples)),
        sum(sample * math.sin(index * angle) for index, sample in enumerate(samples)),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helper", type=Path, default=Path("build/native/meeting-audio"))
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This check requires macOS.")
    helper = args.helper.resolve()
    if not helper.is_file():
        parser.error("Build the native macOS helper first with CMake.")
    with tempfile.TemporaryDirectory(prefix="meeting-recorder-tap-check-") as work:
        players = []
        try:
            for frequency in (SELECTED_TONE, EXCLUDED_TONE):
                tone = Path(work) / f"{frequency}.wav"
                write_tone(tone, frequency)
                players.append(subprocess.Popen(
                    ["/usr/bin/afplay", "-v", "0.12", tone],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ))
            source = selected_source(helper, players[0].pid, players[1].pid)
            samples, age = collect(helper, source)
        finally:
            for player in players:
                terminate(player)
    selected = tone_magnitude(samples, SELECTED_TONE)
    excluded = tone_magnitude(samples, EXCLUDED_TONE)
    ratio = selected / max(excluded, 1e-9)
    print(json.dumps({
        "frames": len(samples),
        "peak": max(map(abs, samples), default=0),
        "first_frame_age_ms": age,
        "selected_to_excluded_tone_ratio": round(ratio, 2),
    }, indent=2))
    return int(len(samples) < RATE // 4 or selected < 0.1 or ratio < 5)


if __name__ == "__main__":
    raise SystemExit(main())
