# Architecture

The PySide6/QML desktop and the CLI call one Python library service. Capture and inference have separate spawned workers. Capture talks to the native Core Audio or WASAPI helper or to the PipeWire/PulseAudio tools on Linux. Audio packets carry frame position and timing information. Each track retains its own monotonic timeline mapping, with a common recording clock for pause, seek, and export.

## Recording data

Each recording directory contains capture state and independent PCM24 WAV segments. Segment publication closes and syncs the file before rename. The manifest records interruptions and holds the process identity while capture is active. Recovery skips live owners and rebuilds the duration from completed segments. Playback renders a disposable mix. Retranscription still uses the original separate tracks. Audio deletion first records a tombstone, then removes source media and cached renders. Export makes an intentional copy outside the managed directory.

## Library and search

APSW opens a local versioned SQLite library with foreign keys and FTS5. Transcript revisions and prompt revisions use stable IDs. Results store the source revision and a complete prompt snapshot. Manual speaker edits create another transcript revision. Portable embeddings store the content digest, provider, model revision, and dimensions. sqlite-vec scores the eligible rows after the meeting/revision scope is applied. Hybrid retrieval uses reciprocal rank fusion. The reranker only sees a bounded shortlist and can fall back to the hybrid order.

Inference jobs persist independently in the local queue. Workers claim jobs using renewable leases and retain completed transcription checkpoints. Recording suppresses new background AI work. Buffered live transcription is a separately authorized worker that reads committed WAVs and creates its own transcript revision. Local embedding jobs find missing vectors without requiring a manual job for each transcription. A version change or incomplete model configuration leaves keyword search available.

## Archives

An archive is a ZIP64 file with a consistent SQLite snapshot, a versioned manifest and content digests, and retained audio and slide files. Password-protected export uses AES ZIP encryption. Import validates member names, checksums, record identity, and schema compatibility. Only allowlisted logical records enter the destination database. The writer uses a transaction for catalog changes, retains conflicting source revisions, and respects tombstones. FTS5 is rebuilt from inserted data and compatible embeddings can be reused. The archive excludes the credential store, processing queue, and machine-specific settings.

## Provider and integration boundaries

The default provider mode is offline. Remote jobs require authorization for that request and recheck offline mode on dispatch. Remote background indexing is authorized per meeting. Credentials use the OS store. The optional FastAPI service has bearer authentication, size and lifetime bounds, and TLS support. Notion, Todoist, and webhook calls require a preview and confirmation. Calendar reads are explicit and scoped to the chosen date range. The optional MCP stdio server exposes read-only tools within an explicit meeting allowlist.

```sh
uv run --extra mcp python -m meeting_recorder.mcp_server --data-dir /path/to/library --meeting MEETING_ID
```
