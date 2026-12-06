"""Clock-aligned, recoverable audio capture in a dedicated process."""

from __future__ import annotations

import collections
import dataclasses
import json
import math
import multiprocessing
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

RATE = 48_000
SEGMENT_FRAMES = 2 * RATE
TRACK_CHANNELS = {"mic": 1, "system": 2}
PACKET = struct.Struct("<IIIIQQ")
SOURCE_TIMEOUT_NS = 2_000_000_000
MAX_EVENTS = 500
_SUBPROCESS_OPTIONS = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _sync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_json(path: Path, document: dict) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".json.part", dir=path.parent)
    partial = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(partial, path)
        _sync_directory(path.parent)
    finally:
        partial.unlink(missing_ok=True)


def _owner_identity(pid: int) -> tuple[bool, str]:
    """Report liveness and, when available, a birth marker to detect PID reuse."""
    if not 0 < pid <= 0x7fff_ffff:
        return False, ""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4]
        kernel.GetProcessTimes.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x0010_1000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5, ""
        try:
            if kernel.WaitForSingleObject(handle, 0) == 0:
                return False, ""
            times = [wintypes.FILETIME() for _ in range(4)]
            if kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                creation = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                return True, f"win32:{creation}"
            return True, ""
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, ""
    except PermissionError:
        return True, ""
    try:
        if sys.platform.startswith("linux"):
            stat = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(") ", 1)[1].split()
            if stat[0] == "Z":
                return False, ""
            return True, f"linux:{stat[19]}"
        if sys.platform == "darwin":
            process = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "lstart=", "-o", "stat="],
                check=True, capture_output=True, text=True, timeout=1,
                env={**os.environ, "LC_ALL": "C"},
            ).stdout.strip().rsplit(maxsplit=1)
            if len(process) == 2:
                return not process[1].startswith("Z"), f"darwin:{process[0]}"
    except (OSError, IndexError, subprocess.SubprocessError):
        pass
    return True, ""


def _helper() -> Path:
    configured = os.environ.get("MEETING_RECORDER_AUDIO_HELPER")
    if configured:
        source = Path(configured).expanduser().resolve()
        if source.is_file():
            return source
        raise RuntimeError("The configured audio helper could not be found.")
    name = "meeting-audio.exe" if sys.platform == "win32" else "meeting-audio"
    package = Path(__file__).resolve().parent
    binary = Path(sys.executable).resolve().parent
    search = (
        package / "bin", package, binary / "bin", binary,
        package.parent / "build" / "native", package.parent / "build" / "native" / "Release",
    )
    for directory in search:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    raise RuntimeError("Native audio helper is missing. Build it with CMake or install the packaged helper.")


def _pactl(what: str) -> list[dict]:
    process = subprocess.run(
        ["pactl", "--format=json", "list", what], capture_output=True, text=True,
        timeout=3, check=True, **_SUBPROCESS_OPTIONS,
    )
    return json.loads(process.stdout)


def _default_source(track: str) -> str:
    command = "get-default-source" if track == "mic" else "get-default-sink"
    result = subprocess.run(
        ["pactl", command], capture_output=True, text=True, timeout=3, check=True, **_SUBPROCESS_OPTIONS,
    ).stdout.strip()
    if not result:
        raise RuntimeError("No default audio device is connected.")
    return result if track == "mic" else result + ".monitor"


def _stream_identity(stream: dict) -> str:
    return str(stream.get("properties", {}).get("application.process.id") or "")


def _pipewire_category(node: dict) -> str:
    kind = node.get("media.class", "")
    for category in ("Audio/Source", "Audio/Sink", "Stream/Output/Audio"):
        if kind == category or kind.startswith(category + "/"):
            return category
    return ""


def _linux_devices() -> dict:
    if shutil.which("pw-dump") and shutil.which("pw-record"):
        try:
            nodes, _ = _pipewire_graph()
        except (subprocess.SubprocessError, ValueError):
            pass
        else:
            microphones = [{"id": "default", "name": "Default microphone"}]
            system = [{"id": "all", "name": "Default output monitor"}]
            for node in nodes:
                kind = _pipewire_category(node)
                name = node.get("node.name")
                label = node.get("node.description") or node.get("application.name") or name
                if kind == "Audio/Source" and name:
                    microphones.append({"id": f"pw-source:{name}", "name": label})
                elif kind == "Audio/Sink" and name:
                    system.append({"id": f"pw-sink:{name}", "name": label})
                elif kind == "Stream/Output/Audio" and node.get("object.serial") and label:
                    system.append({"id": f"pw-stream:{node['object.serial']}", "name": label})
            return {"microphones": microphones, "system": system, "active_apps": []}
    if not shutil.which("pactl") or not shutil.which("parec"):
        raise RuntimeError("Install pw-dump and pw-record for PipeWire, or pactl and parec for PulseAudio.")
    sources = _pactl("sources")
    microphones = [{"id": "default", "name": "Default microphone"}]
    system = [{"id": "all", "name": "Default output monitor"}]
    for source in sources:
        name = source["name"]
        target = system if name.endswith(".monitor") else microphones
        target.append({"id": name, "name": source.get("description") or name})
    sinks = {sink["index"]: sink for sink in _pactl("sinks")}
    for stream in _pactl("sink-inputs"):
        if stream["sink"] not in sinks:
            continue
        pid = _stream_identity(stream)
        if not pid.isdecimal():
            continue
        properties = stream.get("properties", {})
        system.append({
            "id": f"stream:{stream['index']}:{pid}",
            "name": properties.get("application.name") or properties.get("media.name") or f"Stream {stream['index']}",
        })
    return {"microphones": microphones, "system": system, "active_apps": []}


def _pipewire_graph() -> tuple[list[dict], dict[str, str]]:
    graph = subprocess.run(
        ["pw-dump"], capture_output=True, text=True, timeout=3, check=True, **_SUBPROCESS_OPTIONS,
    )
    nodes = []
    defaults = {}
    for item in json.loads(graph.stdout):
        if item.get("type") == "PipeWire:Interface:Node":
            nodes.append(item.get("info", {}).get("props", {}))
        if item.get("type") == "PipeWire:Interface:Metadata" and item.get("props", {}).get("metadata.name") == "default":
            for entry in item.get("metadata", []):
                key = entry.get("key")
                if key not in {"default.audio.source", "default.audio.sink"}:
                    continue
                value = entry.get("value")
                decoded = json.loads(value) if isinstance(value, str) else value
                if isinstance(decoded, dict) and decoded.get("name"):
                    defaults[key] = decoded["name"]
    return nodes, defaults


def _pipewire_target(track: str, selection: str) -> tuple[str, bool] | None:
    if not shutil.which("pw-dump") or not shutil.which("pw-record"):
        return None
    try:
        nodes, defaults = _pipewire_graph()
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    if selection in {"all", "default"}:
        if track == "system":
            selection = "pw-sink:" + defaults.get("default.audio.sink", "")
        else:
            selection = "pw-source:" + defaults.get("default.audio.source", "")
    kind, _, target = selection.partition(":")
    expected = {
        "pw-source": "Audio/Source", "pw-sink": "Audio/Sink", "pw-stream": "Stream/Output/Audio",
    }.get(kind)
    if expected is None:
        return None
    if (track == "mic") != (kind == "pw-source"):
        raise RuntimeError("The selected audio device does not match the requested input.")
    if not target:
        candidates = [node for node in nodes if _pipewire_category(node) == expected]
        if candidates:
            preferred = max(candidates, key=lambda node: int(node.get("priority.session", 0)))
            target = str(preferred.get("node.name", ""))
    identity = "object.serial" if kind == "pw-stream" else "node.name"
    if target and any(_pipewire_category(node) == expected and str(node.get(identity)) == target for node in nodes):
        return target, kind == "pw-sink"
    raise RuntimeError("The selected PipeWire audio source disappeared.")


def devices() -> dict:
    """Discover supported sources without starting capture or requesting permission."""
    try:
        if sys.platform in {"darwin", "win32"} or os.environ.get("MEETING_RECORDER_AUDIO_HELPER"):
            query = subprocess.run(
                [str(_helper()), "--list"], capture_output=True, text=True, timeout=5, check=True,
                **_SUBPROCESS_OPTIONS,
            )
            result = json.loads(query.stdout)
        elif sys.platform.startswith("linux"):
            result = _linux_devices()
        else:
            raise RuntimeError("Audio capture is unavailable for this operating system.")
        return {**result, "error": ""}
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
        return {"microphones": [], "system": [], "active_apps": [], "error": str(exc)}


def _linux_target(track: str, source: str) -> tuple[str, int | None]:
    if source in {"default", "all"}:
        return _default_source(track), None
    if track == "system" and source.startswith("stream:"):
        _, index, pid = source.split(":")
        selected = next((
            stream for stream in _pactl("sink-inputs")
            if stream["index"] == int(index) and _stream_identity(stream) == pid
        ), None)
        if selected is None:
            raise RuntimeError("The selected application audio stream disappeared.")
        sink = next((sink for sink in _pactl("sinks") if sink["index"] == selected["sink"]), None)
        if sink is None:
            raise RuntimeError("The selected application audio sink disappeared.")
        return sink.get("monitor_source_name") or sink["name"] + ".monitor", int(index)
    if source.endswith(".monitor") != (track == "system") or not any(
        item.get("name") == source for item in _pactl("sources")
    ):
        raise RuntimeError("The selected audio device disappeared.")
    return source, None


@dataclasses.dataclass(slots=True)
class Frame:
    track: str
    host_ns: int
    position: int
    rate: int
    channels: int
    payload: bytes
    dropped: bool = False

    @property
    def count(self) -> int:
        return len(self.payload) // (4 * self.channels)


def _read_native(stream, track: str):
    while header := stream.read(PACKET.size):
        if len(header) != PACKET.size:
            break
        size, rate, channels, flags, timestamp, position = PACKET.unpack(header)
        if not 0 < size <= 32_768 or not 8_000 <= rate <= 384_000 or channels not in {1, 2}:
            raise RuntimeError("The native audio helper returned an invalid frame.")
        raw = stream.read(size * channels * 4)
        if len(raw) != size * channels * 4:
            break
        yield Frame(track, timestamp, position, rate, channels, raw, bool(flags & 1))


def _read_linux(stream, track: str):
    frames = 480
    channels = TRACK_CHANNELS[track]
    chunk_size = frames * channels * 4
    position = 0
    while raw := stream.read(chunk_size):
        if len(raw) != chunk_size:
            break
        timestamp = time.monotonic_ns() - 10_000_000
        yield Frame(track, timestamp, position, RATE, channels, raw)
        position += frames


def _read_diagnostics(stream, latest):
    while raw := stream.readline(2048):
        if message := raw.decode(errors="replace").strip():
            latest.append(message)


class _Source:
    def __init__(self, track, selection, output, events):
        self.track = track
        self.selection = selection
        self.output = output
        self.events = events
        self.stop_event = threading.Event()
        self.process = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def _command(self):
        if not sys.platform.startswith("linux") or os.environ.get("MEETING_RECORDER_AUDIO_HELPER"):
            operation = "--microphone" if self.track == "mic" else "--system"
            return [str(_helper()), operation, self.selection], None
        pipewire = _pipewire_target(self.track, self.selection)
        if pipewire is not None:
            target, sink_monitor = pipewire
            properties = {
                "node.dont-fallback": True,
                "node.dont-reconnect": True,
                "node.dont-move": True,
                "stream.capture.sink": sink_monitor,
                "media.name": "Meeting Recorder",
            }
            return [
                "pw-record", "--raw", "--format=f32", f"--rate={RATE}",
                f"--channels={TRACK_CHANNELS[self.track]}", "--latency=30ms",
                f"--target={target}", f"--properties={json.dumps(properties)}", "-",
            ], ("pipewire", pipewire)
        if self.selection.startswith("pw-"):
            raise RuntimeError("The selected PipeWire source is unavailable.")
        target, index = _linux_target(self.track, self.selection)
        command = [
            "parec", "--raw", "--format=float32le", f"--rate={RATE}",
            f"--channels={TRACK_CHANNELS[self.track]}", "--latency-msec=30", "--process-time-msec=10",
            "--client-name=Meeting Recorder", f"--device={target}",
        ]
        if index is not None:
            command.append(f"--monitor-stream={index}")
        return command, ("pulse", (target, index))

    def run(self):
        while not self.stop_event.is_set():
            process = None
            diagnostics = None
            messages = collections.deque(maxlen=8)
            try:
                command, target = self._command()
                process = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    **_SUBPROCESS_OPTIONS,
                )
                self.process = process
                diagnostics = threading.Thread(target=_read_diagnostics, args=(process.stderr, messages), daemon=True)
                diagnostics.start()
                if self.stop_event.is_set():
                    self._terminate(process)
                reader = _read_linux if target is not None else _read_native
                next_check = time.monotonic() + 2
                dropped = False
                for frame in reader(process.stdout, self.track):
                    if self.stop_event.is_set():
                        break
                    if target is not None and time.monotonic() >= next_check:
                        backend, previous = target
                        if backend == "pipewire":
                            route = _pipewire_target(self.track, self.selection)
                        else:
                            route = _linux_target(self.track, self.selection)
                        if route != previous:
                            raise RuntimeError("The selected audio route changed.")
                        next_check = time.monotonic() + 2
                    try:
                        frame.dropped |= dropped
                        self.output.put_nowait(frame)
                        dropped = False
                    except queue.Full:
                        dropped = True
                if not self.stop_event.is_set():
                    status = process.poll()
                    message = "Audio source stopped. Reconnecting to the selected source."
                    if status is not None and diagnostics is not None:
                        diagnostics.join(0.15)
                        if messages:
                            message = messages[-1]
                    self.events.append((self.track, message))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                self.events.append((self.track, str(exc)))
            finally:
                if process is not None:
                    self._terminate(process)
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    if diagnostics is not None:
                        diagnostics.join(0.2)
                    process.stdout.close()
                    process.stderr.close()
                self.process = None
            self.stop_event.wait(2)

    @staticmethod
    def _terminate(process):
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass

    def close(self):
        self.stop_event.set()
        if self.process is not None:
            self._terminate(self.process)


def _pcm24(samples: np.ndarray) -> bytes:
    scaled = np.clip(np.rint(samples * 8_388_608), -8_388_608, 8_388_607).astype("<i4")
    return scaled.reshape(-1).view("u1").reshape(-1, 4)[:, :3].tobytes()


class _TrackWriter:
    def __init__(self, directory: Path, channels: int):
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.channels = channels
        self.committed = 0
        self.buffer = bytearray()

    @property
    def position(self):
        return self.committed + len(self.buffer) // (3 * self.channels)

    def close_segment(self):
        if not self.buffer:
            return
        destination = self.directory / f"{self.committed:012d}.wav"
        partial = destination.with_suffix(".wav.part")
        with partial.open("wb") as file:
            with wave.open(file, "wb") as writer:
                writer.setparams((self.channels, 3, RATE, 0, "NONE", "not compressed"))
                writer.writeframes(self.buffer)
            file.flush()
            os.fsync(file.fileno())
        os.replace(partial, destination)
        self.committed = self.position
        self.buffer.clear()
        _sync_directory(self.directory)

    def place(self, first_frame: int, samples: np.ndarray):
        overlap = self.position - first_frame
        if overlap > 0:
            samples = samples[overlap:]
        if not samples.size:
            return
        if overlap < 0:
            # The frame number of each segment preserves gaps without writing long silence.
            self.close_segment()
            self.committed = first_frame
        stride = 3 * self.channels
        pending = memoryview(_pcm24(samples))
        while pending:
            available = SEGMENT_FRAMES * stride - len(self.buffer)
            self.buffer.extend(pending[:available])
            pending = pending[available:]
            if len(self.buffer) == SEGMENT_FRAMES * stride:
                self.close_segment()


class _Clock:
    """Convert device packets to a common sample count with a bounded phase correction."""

    def __init__(self):
        self.next_frame = None
        self.next_position = None
        self.fraction = 0.0

    def align(self, frame: Frame, offset: int):
        nominal = frame.count * RATE / frame.rate
        discontinuity = (self.next_position is not None and frame.position != self.next_position)
        phase = 0 if self.next_frame is None else offset - self.next_frame
        reset = self.next_frame is None or frame.dropped or discontinuity or abs(phase) > RATE // 20
        start = offset if reset else self.next_frame
        if reset:
            self.fraction = 0
        else:
            # Allow up to 2,000 ppm to bring two independent clocks gradually back in phase.
            nominal += max(-nominal * 0.002, min(nominal * 0.002, phase * 0.02))
        count = max(1, round(nominal + self.fraction))
        self.fraction += nominal - count
        self.next_frame = start + count
        self.next_position = frame.position + frame.count
        return start, count, reset and (frame.dropped or discontinuity or abs(phase) > RATE // 20)

    def fit(self, frame: Frame, offset: int, target_channels: int):
        start, count, gap = self.align(frame, offset)
        samples = np.frombuffer(frame.payload, dtype="<f4").reshape(-1, frame.channels)
        samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
        if target_channels == 1 and frame.channels == 2:
            samples = samples.mean(axis=1, keepdims=True)
        if target_channels == 2 and frame.channels == 1:
            samples = samples.repeat(2, axis=1)
        if len(samples) != count:
            positions = np.arange(count) * len(samples) / count
            source = np.arange(len(samples))
            samples = np.column_stack([
                np.interp(positions, source, samples[:, channel]) for channel in range(target_channels)
            ])
        return start, samples, gap


def _snapshot(status, update):
    try:
        status.put_nowait(update)
    except queue.Full:
        try:
            status.get_nowait()
        except queue.Empty:
            return
        try:
            status.put_nowait(update)
        except queue.Full:
            pass


def _capture_process(directory_string, selections, control, status):
    status.cancel_join_thread()
    directory = Path(directory_string)
    frames = queue.Queue(maxsize=384)
    incoming = collections.deque(maxlen=64)
    events = collections.deque(maxlen=MAX_EVENTS)
    tracks = {}
    sources = []
    offsets = {}
    clocks = {}
    levels = {}
    waveform = {track: collections.deque(maxlen=72) for track in TRACK_CHANNELS}
    missing = set()
    timing_start = time.monotonic_ns()
    elapsed = 0
    elapsed_before = 0
    last_status = 0.0
    state = "recording"
    error = ""
    last_manifest = 0.0
    owner_pid = os.getpid()
    _, owner_origin = _owner_identity(owner_pid)

    def current_frames():
        if state == "recording":
            return elapsed_before + (time.monotonic_ns() - timing_start) * RATE // 1_000_000_000
        return elapsed_before

    def emit(track, message):
        if not events or events[-1]["track"] != track or events[-1]["message"] != message:
            events.append({"track": track, "time_ms": current_frames() * 1000 // RATE, "message": message})

    def report():
        now = time.monotonic_ns()
        return {
            "state": state, "elapsed_ms": elapsed * 1000 // RATE,
            "levels": {
                track: {
                    **levels.get(track, {"peak": 0.0, "rms": 0.0, "clipping": False}),
                    "present": state == "recording" and now - offsets.get(track, 0) < SOURCE_TIMEOUT_NS,
                    "waveform": list(waveform[track]),
                }
                for track in TRACK_CHANNELS
            },
            "events": list(events), "error": error,
        }

    def save_state():
        _write_json(directory / "capture.json", {
            "version": 1, "type": "capture", "rate": RATE, "state": state,
            "duration_frames": elapsed, "tracks": list(selections), "events": list(events), "error": error,
            "owner_pid": owner_pid if state in {"recording", "paused"} else None,
            "owner_origin": owner_origin if state in {"recording", "paused"} else "",
        })

    try:
        for track, source in selections.items():
            tracks[track] = _TrackWriter(directory / track, TRACK_CHANNELS[track])
            clocks[track] = _Clock()
            sources.append(_Source(track, source, frames, incoming))
        save_state()
        for source in sources:
            source.thread.start()
        while True:
            if control.poll():
                try:
                    command = control.recv()
                except EOFError:
                    command = "stop"
                if command == "stop":
                    elapsed = current_frames()
                    state = "stopped"
                    break
                if command == "pause" and state == "recording":
                    elapsed_before = current_frames()
                    state = "paused"
                    for writer in tracks.values():
                        writer.close_segment()
                if command == "resume" and state == "paused":
                    timing_start = time.monotonic_ns()
                    clocks = {track: _Clock() for track in selections}
                    state = "recording"
            while incoming:
                emit(*incoming.popleft())
            try:
                frame = frames.get(timeout=0.03)
            except queue.Empty:
                frame = None
            if frame and state == "recording" and frame.host_ns >= timing_start:
                track = frame.track
                now_ns = time.monotonic_ns()
                if track in missing:
                    emit(track, "Audio resumed after an interruption.")
                    missing.remove(track)
                offsets[track] = now_ns
                host = min(frame.host_ns, now_ns + 20_000_000)
                timeline_frame = elapsed_before + (host - timing_start) * RATE // 1_000_000_000
                first, samples, gap = clocks[track].fit(frame, timeline_frame, TRACK_CHANNELS[track])
                if gap:
                    emit(track, "Audio clock discontinuity.")
                tracks[track].place(first, samples)
                peak = float(np.max(np.abs(samples)))
                levels[track] = {
                    "peak": min(1.0, peak), "rms": min(1.0, math.sqrt(float(np.mean(samples * samples)))),
                    "clipping": peak >= 0.999,
                }
            elapsed = current_frames()
            now = time.monotonic()
            if state == "recording" and time.monotonic_ns() - timing_start > SOURCE_TIMEOUT_NS:
                for track in selections:
                    if track not in missing and time.monotonic_ns() - offsets.get(track, 0) > SOURCE_TIMEOUT_NS:
                        emit(track, "No audio frames are arriving. Check the selected source and permissions.")
                        missing.add(track)
            if now - last_status >= 0.08:
                for track, envelope in waveform.items():
                    envelope.append(levels.get(track, {}).get("peak", 0.0) if track not in missing else 0.0)
                _snapshot(status, report())
                last_status = now
            if now - last_manifest >= 1:
                save_state()
                last_manifest = now
    except Exception as exc:  # noqa: BLE001 - preserve the recorder journal on an unexpected worker failure
        state = "failed"
        error = f"Recording stopped: {exc}"
    finally:
        for source in sources:
            source.close()
        for writer in tracks.values():
            try:
                writer.close_segment()
            except OSError as exc:
                state = "failed"
                error = f"Recording stopped: {exc}"
        elapsed = max([elapsed, *(writer.position for writer in tracks.values())])
        if not any(writer.committed for writer in tracks.values()) and not error:
            state = "failed"
            error = "No valid audio arrived. Check the selected devices and operating system permissions."
        try:
            save_state()
        except OSError:
            pass
        _snapshot(status, report())
        for source in sources:
            if source.thread.is_alive():
                source.thread.join(1.5)


def recover_recording(directory: Path) -> dict | None:
    """Recover a session left open after a crash, discarding only unfinished segments."""
    manifest = directory / "capture.json"
    if not manifest.is_file():
        return None
    state = json.loads(manifest.read_text(encoding="utf-8"))
    if state.get("type") != "capture" or state.get("state") not in {"recording", "paused"}:
        return state
    pid = state.get("owner_pid")
    if isinstance(pid, int) and not isinstance(pid, bool):
        alive, origin = _owner_identity(pid)
        previous = state.get("owner_origin")
        if alive and (not origin or not previous or origin == previous):
            return state
    duration = 0
    for track in TRACK_CHANNELS:
        track_directory = directory / track
        for partial in track_directory.glob("*.wav.part"):
            partial.unlink(missing_ok=True)
        for segment in track_directory.glob("*.wav"):
            if not segment.stem.isdecimal():
                continue
            try:
                with wave.open(str(segment), "rb") as file:
                    duration = max(duration, int(segment.stem) + file.getnframes())
            except (EOFError, OSError, wave.Error):
                continue
    state["state"] = "recovered"
    state["duration_frames"] = duration
    state["owner_pid"] = None
    state["owner_origin"] = ""
    state.setdefault("events", []).append({
        "track": "recording", "time_ms": duration * 1000 // RATE,
        "message": "Recording ended unexpectedly. Completed audio segments were recovered.",
    })
    _write_json(manifest, state)
    return state


class Recorder:
    def __init__(self, directory: Path, *, microphone: str | None = None, system: str | None = None):
        self.directory = Path(directory)
        self.selections = {}
        if microphone != "off":
            self.selections["mic"] = microphone or "default"
        if system != "off":
            self.selections["system"] = "all" if not system or system == "default" else system
        self._process = None
        self._status = None
        self._control = None
        self._state = {"state": "idle", "elapsed_ms": 0, "levels": {}, "events": [], "error": ""}

    def start(self):
        if self._process is not None:
            raise RuntimeError("This recorder has already been started.")
        if not self.selections:
            raise RuntimeError("Choose a microphone or system audio source.")
        if sys.platform.startswith("linux") and not os.environ.get("MEETING_RECORDER_AUDIO_HELPER"):
            if not any(all(shutil.which(command) for command in tooling) for tooling in (
                ("pw-dump", "pw-record"), ("pactl", "parec")
            )):
                raise RuntimeError("Install pw-dump and pw-record for PipeWire, or pactl and parec for PulseAudio.")
        else:
            _helper()
        self.directory.mkdir(parents=True, exist_ok=True)
        if any(self.directory.iterdir()):
            raise RuntimeError("The recording directory already contains audio.")
        context = multiprocessing.get_context("spawn")
        control, child = context.Pipe()
        self._control = control
        self._status = context.Queue(maxsize=8)
        self._process = context.Process(
            target=_capture_process, args=(str(self.directory), self.selections, child, self._status),
            name="Meeting Recorder audio", daemon=True,
        )
        self._process.start()
        child.close()
        self._state["state"] = "recording"

    def pause(self):
        if self._process is not None and self._process.is_alive():
            self._control.send("pause")

    def resume(self):
        if self._process is not None and self._process.is_alive():
            self._control.send("resume")

    def poll(self) -> dict:
        if self._status is None:
            return dict(self._state)
        while True:
            try:
                self._state = self._status.get_nowait()
            except queue.Empty:
                break
        if self._process and not self._process.is_alive() and self._state["state"] in {"recording", "paused"}:
            manifest = recover_recording(self.directory)
            self._state["state"] = manifest["state"] if manifest else "failed"
            self._state["elapsed_ms"] = manifest["duration_frames"] * 1000 // RATE if manifest else 0
            if manifest and manifest.get("error"):
                self._state["error"] = manifest["error"]
            elif not manifest or self._state["state"] == "failed":
                self._state["error"] = "The recording stopped without usable audio or could not finalize."
            if manifest:
                self._state["events"] = manifest["events"]
        return dict(self._state)

    def stop(self) -> dict:
        if self._process is not None:
            if self._process.is_alive():
                try:
                    self._control.send("stop")
                except (BrokenPipeError, EOFError):
                    pass
                self._process.join(5)
                if self._process.is_alive():
                    self._process.terminate()
                    self._process.join(2)
            result = self.poll()
            self._control.close()
            self._status.close()
            self._status.join_thread()
            self._process.close()
            self._process = None
            self._control = None
            self._status = None
            return result
        return self.poll()

    def close(self):
        self.stop()
