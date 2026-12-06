# Meeting Recorder

Meeting Recorder is a local-first desktop app for recording, transcribing, and searching meetings. It captures the microphone and system audio on separate lossless tracks. The library keeps the original audio for playback and retranscription with a different model. Windows, macOS, and Linux share the same Python and QML application.

## Run from source

Install [uv](https://docs.astral.sh/uv/), Python 3.13, [FFmpeg](https://ffmpeg.org/download.html), and CMake for the macOS or Windows capture helper. The lockfile supplies the desktop dependencies. AI models are installed separately and only when you choose them.

```sh
uv sync --locked --extra export
uv run --no-sync meeting-recorder devices
uv run --no-sync meeting-recorder
```

- **macOS 14.4 or later.** Build the native helper with the commands below. Grant Microphone and System Audio Recording access when macOS asks. The app can capture system output or select a supported process, including a browser process. Keep the QuickTime or conferencing output on a device that Core Audio lists.
- **Windows 11.** Build the native helper with a native Visual Studio C++ toolchain. Use `cmake -S native -B build/native -A x64` or `-A ARM64`, then `cmake --build build/native --config Release`. On ARM64, also run `uv run --no-sync python scripts/build_sqlite_vec.py`.
- **Linux.** Install the PipeWire tools (`pw-dump`, `pw-record`) or PulseAudio tools (`pactl`, `parec`), and FFmpeg. On Ubuntu, these are available through `pipewire-bin`, `pulseaudio-utils`, and `ffmpeg`. If an app-specific stream disappears, recording keeps that scope and marks the interruption.

```sh
cmake -S native -B build/native -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_DEPLOYMENT_TARGET=14.4
cmake --build build/native --config Release
```

## Record, review, and move meetings

1. Choose **New recording** and select the microphone or other input device, the system audio source, or both. Use a microphone alone for an in-person meeting or both tracks for a Teams call. Refresh the source list after connecting a USB device. Confirm permission to record. Pause or stop from the recording view. **Import media** can add an existing audio or video file. **Capture slides** uses a separately selected display or window while recording.
2. Select a meeting and choose **Transcribe**. Use the revision selector to compare retranscriptions or edit text and speaker labels. Playback seeks directly from transcript timestamps. **Delete audio** removes managed audio while retaining the transcript, notes, and embeddings. **Delete meeting** removes the meeting and its content.
3. In **Notes** or **Ask**, choose or create a saved prompt. Enter instructions, an optional ordered outline, and an output language. Clinical visit notes and energy committee minutes are editable examples. Results link to the revision and prompt used to generate them. Review generated notes before relying on or sharing them.
4. Search with BM25, vector, hybrid, or reranked retrieval. Configure a local embedding endpoint or authorize a remote provider in **Settings**. Local indexing runs in the background once the embedding provider is configured. Keyword search is available immediately.
5. In **Settings**, use **Export library** for a complete archive and optional password. Use **Restore library** on a new workstation with an empty library or **Merge library** to consolidate archives on the master workstation. Review the preview before applying changes. Older archives cannot revive deleted audio. Independently saved archive copies remain in the locations you chose for them.

For cloud processing, copy your key, then choose **Paste** and **Save key** under **Settings → AI and search**. The app masks the key and clears the field after the system credential store saves it. You can also run `meeting-recorder credential openai`. Turn off Offline mode when you're ready to authorize a specific request. The **Processing queue** shows job errors and retry options. See [inference setup](docs/inference.md) for Whisper, llama.cpp, Parakeet, diarization, and the optional authenticated FastAPI server.

## CLI and diagnostics

```sh
uv run meeting-recorder record --title "Test meeting" --consent
uv run meeting-recorder import /path/to/recording.flac
uv run meeting-recorder list
uv run meeting-recorder transcribe MEETING_ID --provider whisper.cpp
uv run meeting-recorder search "EQ-170" --mode bm25
uv run meeting-recorder export-audio MEETING_ID /path/to/export.flac --track mic
uv run meeting-recorder export-library master.meetinglibrary --password
uv run meeting-recorder preview-merge master.meetinglibrary --password
uv run meeting-recorder --help
```

- If sources are missing, run `meeting-recorder devices` from the same login session. For macOS permission troubleshooting, run the installed app once and check its entries in Privacy & Security. A process capture target may need to be reselected after relaunch.
- If import, playback rendering, or transcription reports FFmpeg missing, put FFmpeg on the launcher's PATH or set `MEETING_RECORDER_FFMPEG` and `MEETING_RECORDER_FFPROBE` to absolute executable paths. The direct WAV track reader can recover a recording even when later processing fails.
- Set `--data-dir` before the command to open a different local library. Keep active SQLite libraries on local filesystems. Use the archive workflow for transfers and backups.
- If Linux cannot save a key, start and unlock a Secret Service keyring. Local recording, import, and keyword search are available without credentials. Slide OCR requires Tesseract and the requested language packs.

## Build and verify

```sh
uv sync --locked --extra test --extra export --extra server --extra package
uv run --no-sync pytest
uv run --no-sync meeting-recorder --data-dir build/smoke-library gui --smoke-test
uv run --no-sync pyinstaller --noconfirm --distpath dist --workpath build/packaging/pyinstaller packaging/desktop.spec
```

Build the native helper first on macOS or Windows. The [CI workflow](.github/workflows/build.yml) creates native test artifacts, then runs packaged-app smoke checks. [Architecture](docs/architecture.md), [validation and support](docs/validation.md), and [third-party components](docs/THIRD_PARTY.md) document storage, release gates, and dependencies.
