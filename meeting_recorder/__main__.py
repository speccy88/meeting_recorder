"""Desktop entry point and automation interface."""

from __future__ import annotations

import argparse
import getpass
import json
import multiprocessing
import sys
import time
from pathlib import Path

from . import __version__
from .paths import data_directory, load_preferences, save_preferences
from .providers import ProviderError


def _output(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meeting-recorder", description="Local-first meeting recorder")
    parser.add_argument("--data-dir", type=Path, help="Library directory")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")
    gui = commands.add_parser("gui", help="Open the desktop application")
    gui.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    commands.add_parser("devices", help="List capture sources")
    commands.add_parser("list", help="List meetings")
    recording = commands.add_parser("record", help="Record from this terminal")
    recording.add_argument("--title", default="Untitled meeting")
    recording.add_argument("--microphone", help="Source identifier, default, or off")
    recording.add_argument("--system", help="Source identifier, default, or off")
    recording.add_argument("--duration", type=float, help="Seconds to record. Ctrl+C stops early.")
    recording.add_argument("--consent", action="store_true", help="Confirm permission to record")
    media = commands.add_parser("import", help="Import an audio or video recording")
    media.add_argument("source", type=Path)
    delete = commands.add_parser("delete-audio", help="Delete audio while retaining the meeting and transcript")
    delete.add_argument("meeting")
    delete.add_argument("--yes", action="store_true", required=True)
    search = commands.add_parser("search", help="Search transcripts")
    search.add_argument("query")
    search.add_argument("--meeting")
    search.add_argument("--revision")
    search.add_argument("--mode", choices=("bm25", "vector", "hybrid", "reranked"), default="bm25")
    search.add_argument("--reranker", choices=("llama.cpp", "openai", "remote"), default="llama.cpp")
    search.add_argument("--authorize-remote", action="store_true")
    transcript = commands.add_parser("transcribe", help="Process the original audio as a new transcript revision")
    transcript.add_argument("meeting")
    transcript.add_argument("--provider", choices=("openai", "whisper.cpp", "parakeet", "remote"), default="openai")
    transcript.add_argument("--model")
    transcript.add_argument("--authorize-remote", action="store_true")
    transcript.add_argument("--queue", action="store_true", help="Queue without immediately running the jobs")
    diarization = commands.add_parser("diarize", help="Identify speaker turns from original audio")
    diarization.add_argument("meeting")
    diarization.add_argument("--revision")
    audio_export = commands.add_parser("export-audio", help="Export a mix or original track")
    audio_export.add_argument("meeting")
    audio_export.add_argument("output", type=Path)
    audio_export.add_argument("--track", choices=("mix", "mic", "system"), default="mix")
    translate = commands.add_parser("translate", help="Stream a retained recording through Realtime translation")
    translate.add_argument("meeting")
    translate.add_argument("--language", required=True)
    translate.add_argument("--limit-seconds", type=float, default=60)
    translate.add_argument("--audio-output", type=Path)
    translate.add_argument("--authorize-remote", action="store_true")
    for command in ("export-library", "preview-merge", "merge-library", "restore-library"):
        transfer = commands.add_parser(command)
        transfer.add_argument("archive", type=Path)
        transfer.add_argument("--password", action="store_true", help="Read archive password securely")
    commands.add_parser("jobs", help="Show the processing queue")
    commands.add_parser("work", help="Process pending jobs and exit")
    offline = commands.add_parser("offline", help="Enable or disable offline mode")
    offline.add_argument("state", choices=("on", "off"))
    credential = commands.add_parser("credential", help="Store a provider credential in the operating system")
    credential.add_argument("provider", choices=("openai", "remote"))
    return parser


def _run(args) -> int:
    from . import archive, media, recording
    from .jobs import Jobs, run_one
    from .library import Library
    from .search import Search

    root = data_directory(args.data_dir)
    command = args.command or "gui"

    if command == "gui":
        from .desktop import run_desktop

        return run_desktop(root, smoke_test=getattr(args, "smoke_test", False))
    if command == "devices":
        _output(recording.devices())
        return 0
    if command == "credential":
        from .providers import save_credential

        value = getpass.getpass("Provider credential: ")
        save_credential(args.provider, value)
        print("Credential stored.")
        return 0
    if command == "offline":
        preferences = load_preferences(root)
        preferences.offline = args.state == "on"
        save_preferences(root, preferences)
        _output({"offline": preferences.offline})
        return 0

    library = Library(root)
    if command == "list":
        _output(library.meetings())
    elif command == "record":
        if not args.consent:
            raise ValueError("Confirm permission to record with --consent.")
        if args.duration is not None and args.duration <= 0:
            raise ValueError("Recording duration must be greater than zero.")
        meeting_id = library.create_meeting(args.title)
        recorder = recording.Recorder(library.media_dir(meeting_id), microphone=args.microphone, system=args.system)
        recorder.start()
        print(f"Recording {meeting_id}. Stop with Ctrl+C.", file=sys.stderr, flush=True)
        deadline = time.monotonic() + args.duration if args.duration is not None else float("inf")
        try:
            while time.monotonic() < deadline:
                if recorder.poll()["state"] not in {"recording", "paused", "starting"}:
                    break
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            status = recorder.stop()
        _output({"meeting_id": meeting_id, **status})
        return int(status.get("state") == "failed")
    elif command == "import":
        meeting_id = library.create_meeting(args.source.stem)
        try:
            media.import_recording(args.source, library.media_dir(meeting_id))
        except Exception:
            library.delete_meeting(meeting_id)
            raise
        _output(library.get_meeting(meeting_id))
    elif command == "delete-audio":
        library.delete_audio(args.meeting)
        media.clear_cache(library.media_dir(args.meeting))
    elif command == "search":
        if args.mode == "bm25":
            _output(Search(library).search(args.query, meeting_id=args.meeting, revision_id=args.revision))
        else:
            prefs = load_preferences(root)
            jobs = Jobs(root)
            identifier = jobs.enqueue("search", {"query": args.query, "mode": args.mode,
                                      "meeting_id": args.meeting, "revision_id": args.revision,
                                      "embedding_provider": prefs.embedding_provider, "reranker": args.reranker},
                                      remote_authorized=args.authorize_remote)
            _run_through(root, jobs, identifier)
    elif command == "transcribe":
        jobs = Jobs(root)
        identifier = jobs.enqueue("transcribe", {"meeting_id": args.meeting, "provider": args.provider,
                                  "model": args.model}, remote_authorized=args.authorize_remote)
        if args.queue:
            _output({"job": identifier})
        else:
            _run_through(root, jobs, identifier)
    elif command == "diarize":
        jobs = Jobs(root)
        identifier = jobs.enqueue("diarize", {"meeting_id": args.meeting, "revision_id": args.revision,
                                  "provider": "pyannote"})
        _run_through(root, jobs, identifier)
    elif command == "export-audio":
        _output({"path": media.export_audio(library.media_dir(args.meeting), args.output, args.track)})
    elif command == "translate":
        import asyncio

        from .translation import translate_recording

        _output(asyncio.run(translate_recording(root, args.meeting, language=args.language, limit=args.limit_seconds,
                                               authorized=args.authorize_remote, output=args.audio_output)))
    elif command in {"export-library", "preview-merge", "merge-library", "restore-library"}:
        action = {"export-library": archive.export_library, "preview-merge": archive.preview_merge,
                  "merge-library": archive.merge_library, "restore-library": archive.restore_library}[command]
        password = getpass.getpass("Archive password: ") if args.password else None
        _output(action(library, args.archive, password=password))
    elif command == "jobs":
        _output(Jobs(root).list())
    elif command == "work":
        jobs = Jobs(root)
        while run_one(root, jobs=jobs):
            pass
    return 0


def _run_through(root, jobs, identifier):
    from .jobs import run_one

    status = jobs.get(identifier)
    while status["status"] == "queued" and run_one(root, jobs=jobs):
        status = jobs.get(identifier)
    if status["status"] == "failed":
        raise RuntimeError(status["error"])
    _output(status.get("result") or {"job": identifier, "status": status["status"]})


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except (OSError, RuntimeError, ValueError, KeyError, ProviderError) as error:
        print(f"Meeting Recorder: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
