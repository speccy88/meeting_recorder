"""Retain source media and render synchronized audio for playback, export, or AI."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

from .recording import RATE, SEGMENT_FRAMES, TRACK_CHANNELS, _sync_directory, _write_json

_SUBPROCESS_OPTIONS = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
_FORMATS = "wav,flac,mp3,aac,ogg,mov,matroska,webm,aiff,caf,asf,avi,mpegts,amr"
_MEDIA_SUFFIXES = {
    ".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".mp4", ".mov", ".mkv",
    ".webm", ".aif", ".aiff", ".caf", ".wma", ".wmv", ".avi", ".ts", ".amr",
}
_ZEROES = b"\0" * (RATE * 2 * 3)
_RF64_THRESHOLD = 0xFFFF_0000


def _binary(name: str) -> str:
    override = os.environ.get(f"MEETING_RECORDER_{name.upper()}")
    binary_name = name + (".exe" if sys.platform == "win32" else "")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        raise RuntimeError(f"The configured {name} executable could not be found.")
    for directory in (
        Path(__file__).resolve().parent / "bin",
        Path(sys.executable).resolve().parent / "bin",
        Path(sys.executable).resolve().parent,
    ):
        packaged = directory / binary_name
        if packaged.is_file():
            return str(packaged)
    installed = shutil.which(name)
    if installed:
        return installed
    if sys.platform == "darwin":
        for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
            candidate = Path(prefix) / binary_name
            if candidate.is_file():
                return str(candidate)
    raise RuntimeError(f"{name} is required for this operation. Install FFmpeg or use a package that includes it.")


def ffmpeg_path() -> str:
    return _binary("ffmpeg")


def _manifest(directory: Path) -> dict:
    source = directory / "capture.json"
    if source.is_file():
        return json.loads(source.read_text(encoding="utf-8"))
    return {}


def _original(directory: Path) -> Path | None:
    candidates = [
        path for path in (directory / "input").glob("source.*")
        if path.is_file() and not path.is_symlink() and path.suffix.lower() in _MEDIA_SUFFIXES
    ]
    if len(candidates) > 1:
        raise RuntimeError("The recording contains multiple original files.")
    return candidates[0] if candidates else None


def _probe(source: Path) -> int:
    command = [
        _binary("ffprobe"), "-v", "error", "-protocol_whitelist", "file",
        "-format_whitelist", _FORMATS, "-select_streams", "a:0", "-show_entries",
        "format=duration:stream=codec_type,duration", "-of", "json", str(source),
    ]
    result = subprocess.run(command, check=False, capture_output=True, timeout=25, **_SUBPROCESS_OPTIONS)
    if result.returncode:
        raise RuntimeError("FFprobe could not open this audio or video file.")
    info = json.loads(result.stdout)
    streams = info.get("streams", [])
    if not streams:
        raise RuntimeError("The imported file does not contain an audio track.")
    for duration in (streams[0].get("duration"), info.get("format", {}).get("duration")):
        try:
            if duration and float(duration) > 0:
                return round(float(duration) * 1000)
        except ValueError:
            continue
    raise RuntimeError("The imported audio duration could not be determined.")


def import_recording(source: Path, directory: Path) -> dict:
    """Copy a supported standalone file without modifying the original."""
    source = Path(source).expanduser().resolve(strict=True)
    directory = Path(directory)
    if not source.is_file() or source.suffix.lower() not in _MEDIA_SUFFIXES:
        raise ValueError("Choose a supported standalone audio or video file.")
    length = _probe(source)
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise RuntimeError("The recording directory already contains audio.")
    input_directory = directory / "input"
    input_directory.mkdir()
    destination = input_directory / ("source" + source.suffix.lower())
    scratch = destination.with_suffix(".part")
    try:
        with source.open("rb") as original, scratch.open("xb") as output:
            shutil.copyfileobj(original, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.replace(scratch, destination)
        _sync_directory(input_directory)
        manifest = {
            "version": 1, "type": "import", "state": "stopped", "rate": RATE,
            "duration_frames": length * RATE // 1000,
        }
        _write_json(directory / "capture.json", manifest)
    except Exception:
        shutil.rmtree(input_directory, ignore_errors=True)
        raise
    return {"path": destination, "elapsed_ms": length, "duration_ms": length}


def _segments(directory: Path, track: str) -> list[tuple[int, int, Path]]:
    result = []
    for item in (directory / track).glob("*.wav"):
        if not item.stem.isdecimal() or item.is_symlink():
            continue
        with wave.open(str(item), "rb") as segment:
            count = segment.getnframes()
            if (segment.getframerate() != RATE or segment.getsampwidth() != 3
                or segment.getnchannels() != TRACK_CHANNELS[track] or not 0 < count <= SEGMENT_FRAMES):
                raise ValueError(f"Invalid recording segment {item.name}.")
        result.append((int(item.stem), count, item))
    return sorted(result)


def duration_ms(directory: Path) -> int:
    directory = Path(directory)
    length = max(0, int(_manifest(directory).get("duration_frames", 0)))
    if not length and (source := _original(directory)):
        return _probe(source)
    for track in TRACK_CHANNELS:
        for start, count, _ in _segments(directory, track):
            length = max(length, start + count)
    return length * 1000 // RATE


def _pcm_frames(segments: list[tuple[int, int, Path]], channels: int, total: int):
    position = 0
    for start, count, file in segments:
        remaining_silence = max(0, start - position) * channels * 3
        while remaining_silence:
            length = min(remaining_silence, len(_ZEROES))
            yield _ZEROES[:length]
            remaining_silence -= length
        overlap = max(0, position - start)
        if overlap >= count:
            continue
        with wave.open(str(file), "rb") as segment:
            segment.setpos(overlap)
            raw = segment.readframes(count - overlap)
            if len(raw) != (count - overlap) * channels * 3:
                raise ValueError(f"Truncated recording segment {file.name}.")
            yield raw
        position = start + count
    remaining_silence = max(0, total - position) * channels * 3
    while remaining_silence:
        length = min(remaining_silence, len(_ZEROES))
        yield _ZEROES[:length]
        remaining_silence -= length


def _render_pcm(
    target: Path, segments: list[tuple[int, int, Path]], channels: int, total: int,
) -> Path:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    long_track = total * channels * 3 >= _RF64_THRESHOLD
    target = target.with_suffix(".flac" if long_track else ".wav")
    if target.is_file():
        return target
    descriptor, name = tempfile.mkstemp(suffix=target.suffix, dir=target.parent)
    os.close(descriptor)
    scratch = Path(name)
    try:
        if long_track:
            command = [
                ffmpeg_path(), "-nostdin", "-loglevel", "error", "-y", "-f", "s24le",
                "-ar", str(RATE), "-ac", str(channels), "-i", "pipe:0",
                "-c:a", "flac", str(scratch),
            ]
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, **_SUBPROCESS_OPTIONS) as process:
                try:
                    for payload in _pcm_frames(segments, channels, total):
                        process.stdin.write(payload)
                finally:
                    process.stdin.close()
                if process.wait():
                    raise RuntimeError("FFmpeg could not render the long recording.")
        else:
            with wave.open(str(scratch), "wb") as output:
                output.setparams((channels, 3, RATE, 0, "NONE", "not compressed"))
                for payload in _pcm_frames(segments, channels, total):
                    output.writeframesraw(payload)
        os.replace(scratch, target)
    finally:
        scratch.unlink(missing_ok=True)
    return target


def _cache_base(directory: Path) -> Path:
    return directory.parent.parent / "cache" / "audio" / directory.name


def clear_cache(directory: Path) -> None:
    cache = _cache_base(Path(directory))
    try:
        if cache.is_symlink():
            cache.unlink()
        else:
            shutil.rmtree(cache)
    except FileNotFoundError:
        pass


def _render_directory(directory: Path, work_dir: Path | None) -> Path:
    if work_dir is not None:
        return Path(work_dir)
    digest = hashlib.sha256()
    for file in sorted(directory.rglob("*")):
        if file.is_file() and not file.is_symlink():
            stat = file.stat()
            digest.update(f"{file.relative_to(directory)}:{stat.st_size}:{stat.st_mtime_ns}\n".encode())
    return _cache_base(directory) / digest.hexdigest()[:20]


def audio_inputs(directory: Path, work_dir: Path | None = None) -> list[Path]:
    """Return independent tracks on the common timeline, or the retained import."""
    directory = Path(directory)
    source = _original(directory)
    if source:
        return [source]
    tracks = {track: _segments(directory, track) for track in TRACK_CHANNELS}
    length = max(0, int(_manifest(directory).get("duration_frames", 0)))
    length = max([length, *(start + count for segments in tracks.values() for start, count, _ in segments)])
    output = _render_directory(directory, work_dir)
    return [
        _render_pcm(output / f"{track}.wav", segments, TRACK_CHANNELS[track], length)
        for track, segments in tracks.items() if segments
    ]


def _ffmpeg_export(inputs: list[Path], output: Path, gains: tuple[float, float] = (1.0, 1.0)) -> None:
    destination = Path(output)
    if destination.suffix.lower() not in {".wav", ".flac"}:
        raise ValueError("Choose a WAV or FLAC destination.")
    if not 0 <= gains[0] <= 4 or not 0 <= gains[1] <= 4:
        raise ValueError("Audio gains must be between 0 and 4.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(suffix=destination.suffix.lower(), dir=destination.parent)
    os.close(descriptor)
    scratch = Path(name)
    command = [ffmpeg_path(), "-nostdin", "-loglevel", "error", "-y"]
    for path in inputs:
        command += ["-protocol_whitelist", "file", "-format_whitelist", _FORMATS, "-i", str(path)]
    if len(inputs) == 2:
        command += [
            "-filter_complex",
            (f"[0:a:0]aformat=channel_layouts=stereo,volume={gains[0]}[mic];"
             f"[1:a:0]aformat=channel_layouts=stereo,volume={gains[1]}[sys];"
             "[mic][sys]amix=inputs=2:duration=longest:normalize=1[a]"),
            "-map", "[a]",
        ]
    else:
        command += ["-map", "0:a:0"]
        if gains[0] != 1:
            command += ["-af", f"volume={gains[0]}"]
    command += ["-c:a", "flac"] if destination.suffix.lower() == ".flac" else ["-c:a", "pcm_s24le", "-rf64", "auto"]
    command += [str(scratch)]
    try:
        result = subprocess.run(command, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                **_SUBPROCESS_OPTIONS)
        if result.returncode:
            raise RuntimeError("FFmpeg could not render the selected audio tracks.")
        os.replace(scratch, destination)
    finally:
        scratch.unlink(missing_ok=True)


def playback_path(directory: Path, work_dir: Path | None = None) -> Path:
    directory = Path(directory)
    inputs = audio_inputs(directory, work_dir)
    if not inputs:
        raise FileNotFoundError("This meeting has no retained audio.")
    if len(inputs) == 1:
        return inputs[0]
    destination = _render_directory(directory, work_dir) / "playback.flac"
    if not destination.is_file():
        _ffmpeg_export(inputs, destination)
    return destination


def export_audio(
    directory: Path, destination: Path, track: str = "mix", *, microphone_gain: float = 1, system_gain: float = 1,
) -> Path:
    if track not in {"mix", *TRACK_CHANNELS}:
        raise ValueError("Select a microphone, system, or mixed export.")
    directory = Path(directory)
    destination = Path(destination).resolve()
    if destination.is_relative_to(directory.resolve()):
        raise ValueError("Choose an export destination outside the retained audio directory.")
    inputs = audio_inputs(directory)
    if track != "mix":
        inputs = [path for path in inputs if path.stem == track]
    if not inputs:
        raise FileNotFoundError("The selected recording track is unavailable.")
    gains = (microphone_gain, system_gain) if len(inputs) == 2 else (
        system_gain if inputs[0].stem == "system" else microphone_gain, 1
    )
    _ffmpeg_export(inputs, destination, gains)
    return destination
