# Validation and support

## Tested during development

- **Apple Silicon macOS 27.2.1.** The Core Audio helper built and ran through the recording CLI. With concurrent synthetic 631 Hz and 523 Hz signals, the Teams virtual microphone and an isolated system process wrote separate 48 kHz PCM24 tracks. Each track isolated its expected tone by about 54 dB and 56 dB respectively. No real meeting audio was used. To repeat the system-process test, build the helper and run `uv run python scripts/check_macos_tap.py --helper build/native/meeting-audio`.
- **Clock and recovery tests.** The three-hour fixture simulates two clocks at ±100 ppm and checks the 20 ms alignment bound. The automated suite also exercises capture-process pause and resume, stale-owner recovery, retained media after re-import, archived deletion markers, and independent library consolidation. The three-hour run is a simulation.
- **OpenAI.** A live synthetic development smoke passed file transcription, French structured notes, multilingual embeddings, and Decisions reranking. Buffered live processing has transport-level tests. Clinical and business data stayed out of live tests.
- **Local storage performance.** The Apple Silicon reference benchmark indexed 4,000 generated bilingual segments with deterministic 512-dimensional vectors in 0.616 s. Over 25 top-10 queries, BM25 measured 1.23 ms median and 1.32 ms p95, vector search 13.19 ms and 15.52 ms, and hybrid 14.33 ms and 16.51 ms. Repeat with `uv run python scripts/benchmark_search.py`. These figures measure SQLite storage and retrieval, excluding model inference.
- **Integrations.** Adapter tests use simulated responses for Notion, Todoist, webhooks, and calendars. A local MCP stdio client verified the meeting allowlist. Tesseract recognized a generated slide.

## Release qualification

| Target | Evidence and work remaining |
| --- | --- |
| Apple Silicon macOS | Native dual-track synthetic loopback through virtual microphone and process tap, source UI and ad-hoc package smoke. Built-in mic, Bluetooth, USB headset, teams/app sessions, and long physical recordings need manual qualification. |
| Intel macOS | CI target and source adapter. Package and physical device qualification pending. |
| Windows x64 and ARM64 | CI targets, WASAPI source, and ARM64 vector build recipe. Verify native packaging, default-device switches, microphones, and process loopback on each target. |
| Ubuntu 24.04 x64 and ARM64 | CI targets, PipeWire and PulseAudio adapters, DEB and AppImage recipes. Verify native sessions, audio routing, Wayland and X11 portals, and package install/upgrade. |
| Debian, Fedora, Arch, Omarchy | Qualify named releases and desktop configurations independently. |
| Local model and server releases | Optional model workers and FastAPI protocol tests. Real model-weight and accelerator performance, Docker image runtime, live capture permissions, and external integrations need environment-specific validation. |

Apple Silicon DMG builds are ad-hoc signed for development. Signing, notarization, and clean-system installation are separate distribution gates. On other targets, collect the commit, package hash, OS version, architecture, audio devices, desktop session, permissions, and capture evidence before calling a target qualified.
