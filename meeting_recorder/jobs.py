"""Persistent, isolated foreground AI jobs and incremental background indexing."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import sqlite3
import tempfile
import time
import wave
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .library import Library
from .paths import load_preferences
from .providers import (
    LOCAL_EMBEDDING_MODEL,
    LOCAL_RERANK_MODEL,
    MAX_OUTPUT_TOKENS,
    OPENAI_EMBEDDING_MODEL,
    OPENAI_RERANK_MODEL,
    OPENAI_TRANSCRIPTION_MODEL,
    REMOTE_ACCOUNT,
    CompatibleProvider,
    OpenAIProvider,
    ProviderError,
    error_message,
    isolated_speech,
    load_settings,
    local_whisper,
    note_instructions,
    read_credential,
    run_process,
    validated_draft,
)

LEASE_SECONDS = 120
JOB_KINDS = {"transcribe", "diarize", "notes", "ask", "index", "search", "models"}
SAMPLE_RATE = 16_000
CHUNK_SECONDS = 55
NOTE_INPUT_BYTES = 68_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    authorized INTEGER NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    result TEXT,
    error TEXT,
    lease TEXT,
    expires REAL NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created);
CREATE TABLE IF NOT EXISTS checkpoints (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (job_id, name)
);
CREATE TABLE IF NOT EXISTS usage (
    id TEXT PRIMARY KEY,
    job_id TEXT,
    capability TEXT NOT NULL,
    model TEXT NOT NULL,
    period TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    state TEXT NOT NULL,
    units TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS embedding_permissions (
    meeting_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    PRIMARY KEY(meeting_id, provider)
);
"""


class Cancelled(Exception):
    pass


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Jobs:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "processing.sqlite3"
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.executescript(_SCHEMA)

    @contextmanager
    def connect(self):
        # Transactions are short and never span an inference call.
        with closing(sqlite3.connect(self.path, timeout=10)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection

    @staticmethod
    def _result(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        data = dict(row)
        for field in ("payload", "result"):
            data[field] = json.loads(data[field]) if data[field] is not None else None
        data["authorized"] = bool(data["authorized"])
        data["cancel_requested"] = bool(data["cancel_requested"])
        return data

    def enqueue(self, kind: str, payload: dict, *, remote_authorized: bool = False) -> str:
        if kind not in JOB_KINDS:
            raise ValueError("Unsupported processing job")
        if any(key in payload for key in ("key", "api_key", "token", "password")):
            raise ValueError("Credentials belong in the operating system credential store")
        payload = {**payload, "_remote_endpoint": load_settings(self.data_dir).remote_url}
        identifier = uuid4().hex
        timestamp = time.time()
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO jobs(id,kind,payload,status,authorized,created,updated) VALUES(?,?,?,'queued',?,?,?)",
                (identifier, kind, _json(payload), int(remote_authorized), timestamp, timestamp),
            )
        return identifier

    def get(self, identifier: str) -> dict | None:
        with self.connect() as connection:
            return self._result(connection.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone())

    def list(self, limit: int = 100) -> list[dict]:
        with self.connect() as connection:
            return [
                self._result(row) for row in connection.execute(
                    "SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (limit,)
                )
            ]

    def cancel(self, identifier: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """UPDATE jobs
                   SET status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
                       cancel_requested=1, updated=?
                   WHERE id=? AND status IN ('queued','running')""",
                (time.time(), identifier),
            )

    def retry(self, identifier: str, *, remote_authorized: bool | None = None) -> None:
        with self.connect() as connection:
            connection.execute(
                """UPDATE jobs SET status='queued', error=NULL, cancel_requested=0,
                       authorized=COALESCE(?,authorized),updated=?,
                       payload=CASE WHEN ?=1 THEN json_set(payload,'$._remote_endpoint',?) ELSE payload END
                   WHERE id=? AND status IN ('failed','cancelled')""",
                (remote_authorized, time.time(), remote_authorized, load_settings(self.data_dir).remote_url,
                 identifier),
            )

    def delete_for_meeting(self, meeting_id: str) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM jobs WHERE json_extract(payload,'$.meeting_id')=?", (meeting_id,))
            connection.execute("DELETE FROM embedding_permissions WHERE meeting_id=?", (meeting_id,))

    def set_embedding_authorization(self, meeting_id: str, provider: str, allowed: bool) -> None:
        if provider not in {"openai", "remote"}:
            raise ValueError("Select a remote embedding provider")
        provider = self._authorization_target(provider)
        with self.connect() as connection:
            if allowed:
                connection.execute("INSERT OR IGNORE INTO embedding_permissions VALUES (?,?)", (meeting_id, provider))
            else:
                connection.execute(
                    "DELETE FROM embedding_permissions WHERE meeting_id=? AND provider=?", (meeting_id, provider)
                )

    def embedding_authorizations(self, provider: str) -> list[str]:
        with self.connect() as connection:
            return [row[0] for row in connection.execute(
                "SELECT meeting_id FROM embedding_permissions WHERE provider=?", (self._authorization_target(provider),)
            )]

    def _authorization_target(self, provider: str) -> str:
        if provider == "remote":
            return f"remote:{load_settings(self.data_dir).remote_url}"
        return provider

    def claim(self) -> dict | None:
        token = uuid4().hex
        timestamp = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """UPDATE jobs SET status=CASE cancel_requested WHEN 1 THEN 'cancelled' ELSE 'queued' END,
                       lease=NULL, expires=0, updated=? WHERE status='running' AND expires<?""",
                (timestamp, timestamp),
            )
            selected = connection.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY (kind='index'),created,id LIMIT 1"
            ).fetchone()
            if selected is None:
                return None
            return self._result(connection.execute(
                """UPDATE jobs SET status='running',lease=?,expires=?,updated=? WHERE id=? RETURNING *""",
                (token, timestamp + LEASE_SECONDS, timestamp, selected["id"]),
            ).fetchone())

    def check(self, job: dict) -> None:
        timestamp = time.time()
        with self.connect() as connection:
            state = connection.execute(
                "SELECT expires FROM jobs WHERE id=? AND lease=? AND status='running' AND cancel_requested=0",
                (job["id"], job["lease"]),
            ).fetchone()
            if state is None:
                raise Cancelled()
            if state["expires"] > timestamp + LEASE_SECONDS / 2:
                return
            cursor = connection.execute(
                """UPDATE jobs SET expires=? WHERE id=? AND lease=? AND status='running' AND cancel_requested=0""",
                (timestamp + LEASE_SECONDS, job["id"], job["lease"]),
            )
            if cursor.rowcount != 1:
                raise Cancelled()

    def finish(self, job: dict, status: str, *, result: dict | None = None, error: str | None = None) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE jobs SET status=CASE cancel_requested WHEN 1 THEN 'cancelled' ELSE ? END,
                       result=?,error=?,updated=?,lease=NULL,expires=0
                   WHERE id=? AND lease=?""",
                (status, _json(result) if result is not None else None, error, time.time(), job["id"], job["lease"]),
            )
            if cursor.rowcount and status in {"completed", "cancelled"}:
                connection.execute("DELETE FROM checkpoints WHERE job_id=?", (job["id"],))

    def checkpoint(self, job: dict, name: str, action):
        self.check(job)
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM checkpoints WHERE job_id=? AND name=?", (job["id"], name)
            ).fetchone()
        if row is not None:
            return json.loads(row["value"])
        value = action()
        self.check(job)
        with self.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO checkpoints VALUES(?,?,?)",
                (job["id"], name, _json(value)),
            )
        return value

    def usage(self) -> dict:
        prefs = load_preferences(self.data_dir)
        period = _billing_month()
        with self.connect() as connection:
            entries = [
                {**dict(item), "units": json.loads(item["units"])}
                for item in connection.execute(
                    "SELECT * FROM usage WHERE period=? ORDER BY created DESC", (period,)
                )
            ]
        total = sum(entry["amount_usd"] for entry in entries)
        return {
            "month": period,
            "estimated_usd": total,
            "estimated_cad": total * prefs.usd_to_cad if prefs.usd_to_cad else None,
            "currency_rate_date": prefs.exchange_rate_date,
            "budget_usd": prefs.monthly_budget_usd,
            "entries": entries,
        }

    def reserve(self, job: dict | None, capability: str, model: str, units: dict, amount: float | None) -> str:
        prefs = load_preferences(self.data_dir)
        identifier = uuid4().hex
        period = _billing_month()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            total = connection.execute(
                "SELECT COALESCE(SUM(amount_usd),0) FROM usage WHERE period=?", (period,)
            ).fetchone()[0]
            if amount is None and prefs.monthly_budget_usd:
                raise ProviderError("A budget is enabled and the selected model has no local price estimate.")
            if prefs.monthly_budget_usd and total + (amount or 0) > prefs.monthly_budget_usd:
                raise ProviderError("The estimated request cost exceeds the monthly OpenAI budget.")
            connection.execute(
                "INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?)",
                (identifier, job["id"] if job else None, capability, model, period, amount or 0,
                 "reserved" if amount is not None else "unpriced", _json(units), time.time()),
            )
        return identifier

    def settle(self, identifier: str, units: dict, amount: float | None, *, failed: bool = False) -> None:
        with self.connect() as connection:
            connection.execute(
                """UPDATE usage SET units=CASE WHEN ?='{}' THEN units ELSE ? END,
                       amount_usd=COALESCE(?,amount_usd),
                       state=CASE WHEN ? THEN 'unknown' WHEN state='unpriced' THEN state ELSE 'estimated' END
                   WHERE id=?""",
                (_json(units), _json(units), amount, failed, identifier),
            )


def _billing_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _cost(capability: str, model: str, units: dict) -> float | None:
    if capability == "transcribe":
        return units["seconds"] / 60 * 0.0045 if model == OPENAI_TRANSCRIPTION_MODEL else None
    tokens_in = units.get("input_tokens", units.get("prompt_tokens", units.get("total_tokens", 0)))
    tokens_out = units.get("output_tokens", units.get("completion_tokens", 0))
    rates = {"text-embedding-3-small": (0.02, 0), "text-embedding-3-large": (0.13, 0),
             "gpt-6.2-sol": (2, 10), "gpt-6-luna": (0.10, 0.50)}
    rate = rates.get(model)
    if rate is None:
        return None
    return (tokens_in * rate[0] + tokens_out * rate[1]) / 1_000_000


def _estimated_units(inputs, *, output: int = 0) -> dict:
    # One token per UTF-8 byte provides a conservative reservation for this bounded text input.
    return {"input_tokens": len(_json(inputs).encode("utf-8")) + 512, "output_tokens": output}


def _bill(jobs: Jobs, job: dict | None, capability: str, model: str, estimate: dict, action):
    identifier = jobs.reserve(job, capability, model, estimate, _cost(capability, model, estimate))
    try:
        value, usage = action()
    except Exception:
        jobs.settle(identifier, {}, None, failed=True)
        raise
    jobs.settle(identifier, usage, _cost(capability, model, usage) if usage else None)
    return value


class JobContext:
    def __init__(self, jobs: Jobs, library: Library, job: dict | None, stop=None, openai_factory=OpenAIProvider):
        self.jobs = jobs
        self.library = library
        self.job = job
        self.stop = stop
        self.openai_factory = openai_factory
        self.settings = load_settings(jobs.data_dir)
        self.preferences = load_preferences(jobs.data_dir)
        self.clients = {}

    def check(self) -> None:
        if self.stop is not None and self.stop.is_set():
            raise Cancelled()
        if self.job is not None:
            self.jobs.check(self.job)

    def allow_remote(self, provider: str) -> None:
        self.check()
        current_settings = load_settings(self.jobs.data_dir)
        if load_preferences(self.jobs.data_dir).offline or current_settings.offline:
            raise ProviderError("Offline mode is enabled.")
        if provider == "remote" and (current_settings.remote_url != self.settings.remote_url or (
            self.job is not None and self.job["payload"].get("_remote_endpoint") != current_settings.remote_url
        )):
            raise ProviderError("The remote endpoint changed. Reauthorize this job for the current destination.")
        if self.job is not None and not self.job["authorized"]:
            raise ProviderError("Authorize sending meeting data to this provider before processing.")
        if self.job is None and (not self.settings.auto_embedding_remote_authorized
                                 or not self.jobs.embedding_authorizations(provider)):
            raise ProviderError("Background remote indexing requires authorization for each meeting.")

    def provider(self, provider: str, capability: str):
        self.check()
        client_key = (provider, capability if provider == "llama.cpp" else "")
        if client_key not in self.clients:
            if provider == "openai":
                self.allow_remote(provider)
                client = self.openai_factory()
            elif provider == "remote":
                self.allow_remote(provider)
                client = CompatibleProvider(self.settings.remote_url, local=False,
                                            token=read_credential(REMOTE_ACCOUNT))
            elif provider == "llama.cpp":
                endpoint = {
                    "notes": self.settings.llama_notes_url,
                    "embeddings": self.settings.llama_embedding_url,
                    "rerank": self.settings.llama_rerank_url,
                }.get(capability)
                if not endpoint:
                    raise ProviderError("Configure the local llama.cpp endpoint for this capability in Settings.")
                client = CompatibleProvider(endpoint, local=True)
            else:
                raise ProviderError("The selected provider does not support this operation.")
            self.clients[client_key] = client
        return self.clients[client_key]

    def call(self, provider: str, capability: str, model: str, estimate: dict, action):
        self.check()
        if provider in {"openai", "remote"}:
            self.allow_remote(provider)
        if provider == "openai":
            return _bill(self.jobs, self.job, capability, model, estimate, action)
        value, _usage = action()
        return value

    def close(self) -> None:
        for client in self.clients.values():
            client.close()


def _audio_chunks(source: Path, working: Path, check):
    import numpy as np

    from .media import ffmpeg_path

    normalized = working / f"{source.stem}-normalized.wav"
    run_process(
        [str(ffmpeg_path()), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
         "-i", str(source), "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-c:a", "pcm_s16le", "-y", str(normalized)],
        check,
    )
    with wave.open(str(normalized)) as stream:
        position = 0
        while True:
            check()
            data = stream.readframes(SAMPLE_RATE * CHUNK_SECONDS)
            if not data:
                break
            length = len(data) // 2
            if length == SAMPLE_RATE * CHUNK_SECONDS:
                # Prefer a naturally quiet cut in the last 10 seconds when one exists.
                frames = np.frombuffer(data, dtype="<i2").astype(np.int32)
                quarter = SAMPLE_RATE // 4
                tail = frames[-10 * SAMPLE_RATE:].reshape(-1, quarter)
                quiet = np.flatnonzero(np.max(np.abs(tail), axis=1) < 360)
                if quiet.size:
                    length -= (len(tail) - int(quiet[-1]) - 1) * quarter
                    data = data[:length * 2]
                    stream.setpos(position + length)
            start, end = position * 1_000 // SAMPLE_RATE, (position + length) * 1_000 // SAMPLE_RATE
            position += length
            if not any(data):
                continue
            chunk = working / f"{source.stem}-{start}.wav"
            with wave.open(str(chunk), "wb") as destination:
                destination.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
                destination.writeframes(data)
            try:
                yield chunk, start, end
            finally:
                chunk.unlink(missing_ok=True)
    normalized.unlink(missing_ok=True)


def _transcribe(ctx: JobContext, payload: dict) -> dict:
    from .media import audio_inputs

    identifier = ctx.job["id"]
    meeting_id = payload["meeting_id"]
    meeting = ctx.library.get_meeting(meeting_id)
    previous = next((item for item in ctx.library.transcripts(meeting_id) if item["id"] == identifier), None)
    if previous is not None:
        return {"revision_id": identifier, "segments": len(ctx.library.segments(identifier))}
    if meeting["audio_deleted"]:
        raise ProviderError("This meeting’s retained audio was deleted.")
    provider = payload.get("provider", "openai")
    model = payload.get("model") or (
        ctx.preferences.transcription_model if provider == "openai" else
        Path(ctx.settings.whisper_model).name if provider == "whisper.cpp" else
        Path(ctx.settings.parakeet_model).name if provider == "parakeet" else ""
    )
    if not model:
        raise ProviderError("Select a speech-to-text model before processing.")
    if provider in {"openai", "remote"}:
        ctx.allow_remote(provider)
    languages = payload.get("languages") or ["en", "fr"]
    keywords = payload.get("keywords") or []
    variant = hashlib.sha256(_json([provider, model, languages, keywords, payload.get("_remote_endpoint"),
                                   ctx.settings.whisper_model, ctx.settings.parakeet_model]).encode()).hexdigest()
    segments = []

    def check_audio():
        ctx.check()
        if ctx.library.get_meeting(meeting_id)["audio_deleted"]:
            raise Cancelled()

    with tempfile.TemporaryDirectory(prefix="meeting-recorder-ai-") as temporary:
        working = Path(temporary)
        for source in audio_inputs(ctx.library.media_dir(meeting_id), work_dir=working):
            track = source.stem if source.stem in {"mic", "system"} else "imported"
            for path, start, end in _audio_chunks(source, working, check_audio):
                def infer(path=path, start=start, end=end):
                    check_audio()
                    if provider == "whisper.cpp":
                        return local_whisper(path, ctx.settings.whisper_executable, ctx.settings.whisper_model,
                                             check_audio)
                    if provider == "parakeet":
                        return isolated_speech(path, ctx.settings.parakeet_python, ctx.settings.parakeet_model,
                                               "parakeet", check_audio)
                    client = ctx.provider(provider, "transcribe")
                    units = {"seconds": (end - start) / 1_000}
                    return ctx.call(
                        provider, "transcribe", model, units,
                        lambda: (client.transcribe(path, model, languages=languages, keywords=keywords), units),
                    )

                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                reply = ctx.jobs.checkpoint(ctx.job, f"transcribe:{variant}:{track}:{start}:{digest}", infer)
                text = str(reply.get("text", "")).strip()
                if reply.get("segments"):
                    for item in reply["segments"]:
                        local_start = min(end - start, max(0, int(item["start_ms"])))
                        local_end = min(end - start, max(local_start, int(item["end_ms"])))
                        segments.append({"start_ms": start + local_start, "end_ms": start + local_end,
                                         "text": item["text"], "track": track, "language": reply.get("language")})
                elif text:
                    segments.append({"start_ms": start, "end_ms": end, "text": text, "track": track,
                                     "language": reply.get("language")})
    check_audio()
    if not segments:
        raise ProviderError("The selected model found no speech in the retained audio.")
    segments.sort(key=lambda item: (item["start_ms"], item["track"]))
    result_id = ctx.library.add_transcript(
        meeting_id, segments, model=model, revision_id=identifier, parent_id=payload.get("parent_id"),
        settings={"provider": provider, "languages": languages, "keywords": keywords,
                  "timestamp_precision": "coarse" if provider == "openai" else "segment"},
    )
    return {"revision_id": result_id, "segments": len(segments)}


def _diarize(ctx: JobContext, payload: dict) -> dict:
    from .media import audio_inputs, ffmpeg_path

    identifier = ctx.job["id"]
    meeting_id = payload["meeting_id"]
    name = Path(ctx.settings.diarization_model).name
    revisions = ctx.library.transcripts(meeting_id)
    revision_id = payload.get("revision_id") or next(
        (revision["id"] for revision in revisions if revision["kind"] == "original"), None,
    )
    if not revision_id or revision_id not in {row["id"] for row in revisions}:
        raise ProviderError("Transcribe this meeting before running speaker diarization.")
    if not name:
        raise ProviderError("Configure a local pyannote pipeline in Settings.")
    existing = next((item for item in ctx.library.results(meeting_id) if item["id"] == identifier), None)
    if existing:
        return {"result_id": identifier, "revision_id": revision_id, "output": existing["output"]}

    def check_audio():
        ctx.check()
        if ctx.library.get_meeting(meeting_id)["audio_deleted"]:
            raise Cancelled()

    if ctx.library.get_meeting(meeting_id)["audio_deleted"]:
        raise ProviderError("This meeting’s retained audio was deleted.")
    speaker_ranges = []
    with tempfile.TemporaryDirectory(prefix="meeting-recorder-diarization-") as temporary:
        working = Path(temporary)
        for source in audio_inputs(ctx.library.media_dir(meeting_id), work_dir=working):
            check_audio()
            track = source.stem if source.stem in {"mic", "system"} else "imported"
            normalized = working / f"{track}-speech.wav"
            run_process([str(ffmpeg_path()), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                         "-i", str(source), "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
                         "-c:a", "pcm_s16le", "-y", str(normalized)], check_audio)
            reply = isolated_speech(normalized, ctx.settings.diarization_python, ctx.settings.diarization_model,
                                    "pyannote", check_audio, device=ctx.settings.diarization_device)
            speaker_ranges.extend({**item, "track": track} for item in reply["speakers"])
    check_audio()
    speaker_ranges.sort(key=lambda item: (item["start_ms"], item["track"]))
    if not speaker_ranges:
        raise ProviderError("The pipeline found no speaker turns in the retained audio.")
    transcript = ctx.library.segments(revision_id)
    sections = []
    grouped = {}
    for turn in speaker_ranges:
        grouped.setdefault((turn["track"], turn["speaker"]), []).append(turn)
    for (track, speaker), turns in sorted(grouped.items()):
        evidence = [row for row in transcript if (not row.get("track") or row["track"] == track)
                    and any(row["start_ms"] < turn["end_ms"] and row["end_ms"] > turn["start_ms"] for turn in turns)]
        lines = [f"- {turn['start_ms'] / 1000:.2f}s – {turn['end_ms'] / 1000:.2f}s" for turn in turns]
        sections.append({"heading": f"{track} · {speaker}", "markdown": "\n".join(lines),
                         "evidence": [item["id"] for item in evidence],
                         "sources": [{key: row[key] for key in ("id", "start_ms", "end_ms", "track", "revision_id")}
                                     for row in evidence]})
    output = {"title": "Speaker diarization", "sections": sections, "speaker_ranges": speaker_ranges}
    result_id = ctx.library.save_result(meeting_id, revision_id, {"provider": "pyannote"}, name, output,
                                        result_id=identifier)
    return {"result_id": result_id, "revision_id": revision_id, "output": output}


def _note_batches(rows: list[dict]):
    batch, size = [], 0
    for row in rows:
        row_size = len(_json(row).encode("utf-8"))
        if row_size > NOTE_INPUT_BYTES:
            raise ProviderError("A transcript segment is too large for analysis. Split it in the transcript editor.")
        if batch and size + row_size > NOTE_INPUT_BYTES:
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += row_size
    if batch:
        yield batch


def _notes(ctx: JobContext, payload: dict) -> dict:
    identifier = ctx.job["id"]
    meeting_id = payload["meeting_id"]
    provider = payload.get("provider", "openai")
    model = payload.get("model") or (ctx.preferences.analysis_model if provider == "openai" else ctx.settings.notes_model)
    if not model:
        raise ProviderError("Select a language model before processing.")
    revisions = ctx.library.transcripts(meeting_id)
    revision_id = payload.get("revision_id") or next(
        (revision["id"] for revision in revisions if revision["kind"] == "original"), None,
    )
    if not revision_id or revision_id not in {row["id"] for row in revisions}:
        raise ProviderError("Transcribe this meeting before generating notes.")
    existing = next((item for item in ctx.library.results(meeting_id) if item["id"] == identifier), None)
    if existing:
        return {"result_id": identifier, "revision_id": revision_id, "output": existing["output"]}
    question = payload.get("question") if ctx.job["kind"] == "ask" else None
    if ctx.job["kind"] == "ask" and not question:
        raise ProviderError("Enter a question before processing.")
    prompt = payload.get("prompt") or {}
    variant = hashlib.sha256(_json([provider, model, revision_id, prompt, question, ctx.settings.reasoning_effort,
                                   payload.get("_remote_endpoint")]).encode()).hexdigest()
    rows = [
        {key: row[key] for key in ("id", "start_ms", "end_ms", "track", "revision_id", "text") if key in row}
        for row in ctx.library.segments(revision_id)
    ]
    if not rows:
        raise ProviderError("This transcript revision contains no text.")
    client = ctx.provider(provider, "notes")

    def draft(records, evidence, partial):
        instructions = note_instructions(prompt, question, intermediate=partial)
        units = _estimated_units([instructions, records], output=MAX_OUTPUT_TOKENS)
        reply = ctx.call(provider, "notes", model, units,
                         lambda: client.notes(model, instructions, records, ctx.settings.reasoning_effort))
        return validated_draft(reply, evidence, prompt)

    source_rows = rows
    batches = list(_note_batches(rows))
    if len(batches) > 1:
        # Join evidence-linked partial drafts in bounded passes. The final draft resolves to original source IDs.
        level = 0
        while len(batches) > 1:
            partials = []
            for index, batch in enumerate(batches):
                evidence = rows if level else batch
                partial = ctx.jobs.checkpoint(
                    ctx.job, f"notes:{variant}:partial:{level}:{index}",
                    lambda batch=batch, evidence=evidence: draft(batch, evidence, True),
                )
                partials.append({"id": f"partial_{level}_{index}", "partial": partial})
            next_batches = list(_note_batches(partials))
            if len(next_batches) >= len(batches):
                raise ProviderError("The model could not condense the long transcript within the analysis limit.")
            batches = next_batches
            level += 1
        source_rows = batches[0]
    output = ctx.jobs.checkpoint(ctx.job, f"notes:{variant}:final", lambda: draft(source_rows, rows, False))
    ctx.check()
    ctx.library.get_meeting(meeting_id)
    result_id = ctx.library.save_result(meeting_id, revision_id, prompt, model, output, question=question,
                                        result_id=identifier)
    return {"result_id": result_id, "revision_id": revision_id, "output": output}


def _embedding_space(ctx: JobContext, provider: str):
    from .search import EmbeddingSpace

    model = ((ctx.preferences.embedding_model or OPENAI_EMBEDDING_MODEL) if provider == "openai"
             else (ctx.settings.embedding_model or LOCAL_EMBEDDING_MODEL))
    revision = ctx.settings.embedding_revision or (
        "openai-2026-12" if provider == "openai" else ""
    )
    dimensions = ctx.settings.embedding_dimensions or (
        (3072 if model == "text-embedding-3-large" else 1536) if provider == "openai"
        else 1024 if provider == "llama.cpp" else 0
    )
    if not revision or not dimensions:
        raise ProviderError("Configure the embedding model revision and vector dimensions in Settings.")
    return EmbeddingSpace(provider, model, revision, dimensions)


def _embed(ctx: JobContext, space, texts: list[str], *, query: bool = False):
    client = ctx.provider(space.provider, "embeddings")
    if query and space.provider == "llama.cpp" and space.model.startswith("Qwen3-Embedding"):
        texts = [
            "Instruct: Given a question, retrieve passages from meeting transcripts that answer it.\nQuery: " + text
            for text in texts
        ]
    return ctx.call(space.provider, "embeddings", space.model, _estimated_units(texts),
                    lambda: client.embed(texts, space.model, space.dimensions))


def _index(ctx: JobContext, provider: str, meeting_id: str | None = None) -> int:
    from .search import Search

    meeting_ids = [meeting_id] if meeting_id else None
    if provider in {"openai", "remote"}:
        if ctx.job is None:
            meeting_ids = ctx.jobs.embedding_authorizations(provider)
        elif not meeting_id:
            raise ProviderError("Select and authorize a meeting for remote indexing.")
        if not meeting_ids:
            return 0
        ctx.allow_remote(provider)
    space = _embedding_space(ctx, provider)
    return Search(ctx.library).index_pending(space, lambda texts: _embed(ctx, space, texts), limit=16,
                                             meeting_ids=meeting_ids)


def _search(ctx: JobContext, payload: dict) -> dict:
    from .search import Search

    query = str(payload.get("query") or "").strip()
    if not query:
        return {"hits": [], "mode": "bm25"}
    mode = payload.get("mode", "hybrid")
    wants_rerank = mode == "reranked"
    scope = {key: payload[key] for key in ("meeting_id", "revision_id") if payload.get(key)}
    limit = min(100, max(1, int(payload.get("limit", 20))))
    provider = payload.get("embedding_provider") or ctx.preferences.embedding_provider
    search = Search(ctx.library)
    warning = None
    lexical_only = False
    space = None
    vector = None
    if mode != "bm25":
        try:
            space = _embedding_space(ctx, provider)
            indexed, _total = search.coverage(space, meeting_id=scope.get("meeting_id"))
            if not indexed:
                raise ProviderError("Embeddings for this library or meeting are still pending.")
            vector = _embed(ctx, space, [query], query=True)[0]
        except Exception as error:
            if isinstance(error, Cancelled):
                raise
            warning = error_message(error)
            lexical_only = True
    if mode == "bm25" or lexical_only:
        mode = "bm25"
    base_mode = "hybrid" if mode == "reranked" else mode
    hits = search.search(query, base_mode, embedding=vector, space=space,
                         limit=max(20, limit) if wants_rerank else limit, **scope)
    if wants_rerank and hits:
        reranker = payload.get("reranker", "llama.cpp")
        candidate_count = min(20, len(hits))
        candidates = hits[:candidate_count]
        model = payload.get("rerank_model") or (
            OPENAI_RERANK_MODEL if reranker == "openai" else LOCAL_RERANK_MODEL
        )
        try:
            client = ctx.provider(reranker, "rerank")
            inputs = [query, [candidate["text"] for candidate in candidates]]
            ranking = ctx.call(reranker, "rerank", model, _estimated_units(inputs, output=512),
                               lambda: client.rerank(query, candidates, model))
            hits = [candidates[index] for index in ranking] + hits[candidate_count:]
            mode = "reranked"
        except Exception as error:
            if isinstance(error, Cancelled):
                raise
            warning = error_message(error)
            mode = base_mode
    return {"hits": hits[:limit], "mode": mode, **({"degraded": warning} if warning else {})}


def run_one(data_dir: Path, *, stop=None, jobs: Jobs | None = None, openai_factory=OpenAIProvider) -> bool:
    jobs = jobs or Jobs(data_dir)
    job = jobs.claim()
    if job is None:
        return False
    ctx = None
    try:
        ctx = JobContext(jobs, Library(data_dir), job, stop, openai_factory)
        payload = job["payload"]
        kind = job["kind"]
        if kind == "transcribe":
            result = _transcribe(ctx, payload)
        elif kind == "diarize":
            result = _diarize(ctx, payload)
        elif kind in {"notes", "ask"}:
            result = _notes(ctx, payload)
        elif kind == "index":
            provider = payload.get("provider") or ctx.preferences.embedding_provider
            total = 0
            while count := _index(ctx, provider, payload.get("meeting_id")):
                total += count
            result = {"indexed": total}
        elif kind == "search":
            result = _search(ctx, payload)
        else:
            provider = payload.get("provider", "openai")
            result = {"models": ctx.provider(provider, payload.get("capability", "notes")).model_ids()}
        ctx.check()
        jobs.finish(job, "completed", result=result)
    except Cancelled:
        if stop is not None and stop.is_set():
            with jobs.connect() as connection:
                connection.execute(
                    """UPDATE jobs SET status=CASE cancel_requested WHEN 1 THEN 'cancelled' ELSE 'queued' END,
                       lease=NULL,expires=0,updated=? WHERE id=? AND lease=?""",
                    (time.time(), job["id"], job["lease"]),
                )
        else:
            jobs.finish(job, "cancelled")
    except Exception as error:  # noqa: BLE001 - isolate failures at the durable job boundary.
        jobs.finish(job, "failed", error=error_message(error))
    finally:
        if ctx:
            ctx.close()
    return True


def _worker_main(data_dir: str, stop, recording_active) -> None:
    directory = Path(data_dir)
    jobs = Jobs(directory)
    background_after = 0.0
    while not stop.is_set():
        if recording_active.is_set():
            stop.wait(0.5)
            continue
        try:
            if run_one(directory, stop=stop, jobs=jobs):
                continue
            settings = load_settings(directory)
            provider = settings.auto_embedding_provider
            if (provider == "disabled" and settings.llama_embedding_url and settings.embedding_revision
                    and load_preferences(directory).embedding_provider == "llama.cpp"):
                provider = "llama.cpp"
            if provider != "disabled" and time.monotonic() >= background_after:
                background_after = time.monotonic() + 15
                context = JobContext(jobs, Library(directory), None, stop)
                try:
                    if _index(context, provider):
                        background_after = time.monotonic() + 1
                finally:
                    context.close()
        except Exception:  # noqa: BLE001 - leave indexing pending after any provider failure.
            # A native or remote background embedding failure leaves work pending.
            background_after = time.monotonic() + 60
        stop.wait(0.5)


class Worker:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.context = multiprocessing.get_context("spawn")
        self.stop_event = self.context.Event()
        self.recording_active = self.context.Event()
        self.process = None

    def start(self) -> None:
        if self.process is not None and self.process.is_alive():
            return
        self.stop_event.clear()
        self.process = self.context.Process(
            target=_worker_main,
            args=(str(self.data_dir), self.stop_event, self.recording_active),
            name="Meeting Recorder Processing",
            daemon=True,
        )
        self.process.start()

    def set_recording_active(self, active: bool) -> None:
        if active:
            self.recording_active.set()
        else:
            self.recording_active.clear()

    def stop(self) -> None:
        if self.process is None:
            return
        self.stop_event.set()
        self.process.join(timeout=2)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(timeout=2)
        self.process.close()
        self.process = None

    close = stop
