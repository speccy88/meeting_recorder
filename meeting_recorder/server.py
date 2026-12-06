"""Optional authenticated local inference service. Run with python -m meeting_recorder.server."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import Headers

from .providers import (
    CHUNK_BYTES,
    LOCAL_EMBEDDING_MODEL,
    LOCAL_RERANK_MODEL,
    CompatibleProvider,
    ProviderError,
    error_message,
    local_whisper,
    run_process,
)

JobKind = Literal["notes", "embeddings", "rerank", "transcribe"]
BODY_LIMIT = CHUNK_BYTES + 200_000
JOB_LIMIT = 64
QUEUE_BYTES = 96_000_000
DEFAULT_TTL = 900


class Cancelled(Exception):
    pass


class RequestLimits:
    def __init__(self, app, token: str):
        self.app = app
        self.token = b"Bearer " + token.encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        candidate = headers.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(candidate, self.token):
            response = JSONResponse({"detail": "Valid bearer authorization is required."}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        if scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        length = headers.get("content-length")
        if length is None or not length.isascii() or not length.isdecimal() or len(length) > 9:
            await JSONResponse({"detail": "A valid Content-Length is required."}, status_code=411)(
                scope, receive, send
            )
            return
        declared = int(length)
        if declared > BODY_LIMIT:
            await JSONResponse({"detail": "The input exceeds the server limit."}, status_code=413)(
                scope, receive, send
            )
            return
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > declared:
                    raise HTTPException(413, "The input exceeds its declared length.")
            return message

        await self.app(scope, bounded_receive, send)


class ServerSettings(BaseModel):
    data_dir: Path
    whisper_executable: str = ""
    whisper_model: str = ""
    notes_endpoint: str = ""
    notes_model: str = ""
    embedding_endpoint: str = ""
    embedding_model: str = LOCAL_EMBEDDING_MODEL
    dimensions: int = Field(default=1024, ge=1, le=8192)
    rerank_endpoint: str = ""
    rerank_model: str = LOCAL_RERANK_MODEL
    ttl_seconds: int = Field(default=DEFAULT_TTL, ge=60, le=86_400)


class JobRequest(BaseModel):
    kind: Literal["notes", "embeddings", "rerank"]
    model: str = Field(default="", max_length=256)
    instructions: str = Field(default="", max_length=20_000)
    records: list[dict] = Field(default_factory=list, max_length=1024)
    input: list[Annotated[str, Field(max_length=16_000)]] = Field(default_factory=list, max_length=32)
    query: str = Field(default="", max_length=4_000)
    documents: list[Annotated[str, Field(max_length=4_000)]] = Field(default_factory=list, max_length=20)


class EmbeddingsRequest(BaseModel):
    model: str = Field(default="", max_length=256)
    input: str | list[str]
    encoding_format: Literal["float"] = "float"


class ChatMessage(BaseModel):
    role: Literal["system", "user"]
    content: str


class ChatRequest(BaseModel):
    model: str = Field(default="", max_length=256)
    messages: list[ChatMessage] = Field(min_length=1, max_length=2)


class RerankRequest(BaseModel):
    model: str = Field(default="", max_length=256)
    query: str = Field(max_length=4_000)
    documents: list[Annotated[str, Field(max_length=4_000)]] = Field(max_length=20)
    top_n: int | None = Field(default=None, ge=1, le=20)


def _choose_model(requested: str, configured: str) -> str:
    if not configured:
        raise ProviderError("The server has no model configured for this capability.")
    if requested and requested != configured:
        raise ProviderError("The requested model is not configured on this server.")
    return configured


class InferenceService:
    def __init__(self, settings: ServerSettings):
        self.settings = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.processing = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-inference")
        self.jobs: dict[str, dict] = {}
        self.requests: dict[str, tuple[str, str]] = {}

    def capabilities(self) -> dict:
        settings = self.settings
        return {
            "transcribe": [Path(settings.whisper_model).name] if settings.whisper_executable
            and settings.whisper_model else [],
            "notes": [settings.notes_model] if settings.notes_endpoint and settings.notes_model else [],
            "embeddings": [settings.embedding_model] if settings.embedding_endpoint else [],
            "rerank": [settings.rerank_model] if settings.rerank_endpoint else [],
        }

    def expire(self) -> None:
        with self.lock:
            now = time.monotonic()
            for identifier, job in list(self.jobs.items()):
                if job["status"] in {"queued", "running"} and job["expiry"] <= now:
                    job["cancel"].set()
                if job["status"] not in {"queued", "running"} and job["expiry"] <= now:
                    del self.jobs[identifier]
            for key, (identifier, _) in list(self.requests.items()):
                if identifier not in self.jobs:
                    del self.requests[key]

    def submit(self, kind: JobKind, model: str, action, *, key: str | None = None, digest: str = "",
               weight: int = 0) -> str:
        self.expire()
        if key is not None and not (key.isascii() and 1 <= len(key) <= 128 and key.isprintable()):
            raise HTTPException(400, "Invalid idempotency key.")
        with self.lock:
            if key in self.requests:
                identifier, previous = self.requests[key]
                if previous != digest:
                    raise HTTPException(409, "This idempotency key already targets a different input.")
                return identifier
            pending = sum(item["weight"] for item in self.jobs.values())
            if len(self.jobs) >= JOB_LIMIT or pending + weight > QUEUE_BYTES:
                raise HTTPException(503, "The inference queue is full. Try again later.")
            identifier = uuid4().hex
            job = {
                "id": identifier, "kind": kind, "model": model, "status": "queued", "result": None,
                "error": None, "cancel": threading.Event(), "weight": weight,
                "expiry": time.monotonic() + self.settings.ttl_seconds,
            }
            self.jobs[identifier] = job
            if key is not None:
                self.requests[key] = (identifier, digest)

        def check():
            if job["cancel"].is_set():
                raise Cancelled()

        def run():
            try:
                check()
                with self.lock:
                    job["status"] = "running"
                reply = action(check)
                check()
                with self.lock:
                    job["status"] = "completed"
                    job["result"] = reply
            except Cancelled:
                with self.lock:
                    job["status"] = "cancelled"
            except Exception as error:  # noqa: BLE001 - keep request data out of server diagnostics.
                with self.lock:
                    job["status"] = "failed"
                    job["error"] = error_message(error)
            finally:
                with self.lock:
                    job["expiry"] = time.monotonic() + self.settings.ttl_seconds
                    job["weight"] = 0

        self.executor.submit(run)
        return identifier

    def get(self, identifier: str) -> dict:
        self.expire()
        with self.lock:
            job = self.jobs.get(identifier)
            if job is None:
                raise HTTPException(404, "Unknown or expired inference job.")
            return {key: job[key] for key in ("id", "kind", "model", "status", "result", "error")}

    def cancel(self, identifier: str) -> None:
        with self.lock:
            job = self.jobs.get(identifier)
            if job is None:
                raise HTTPException(404, "Unknown or expired inference job.")
            if job["status"] in {"queued", "running"}:
                job["cancel"].set()

    def close(self) -> None:
        with self.lock:
            for job in self.jobs.values():
                job["cancel"].set()
        self.executor.shutdown(wait=True, cancel_futures=True)

    def json_job(self, request: JobRequest, check=lambda: None) -> dict:
        settings = self.settings
        endpoints = {
            "notes": (settings.notes_endpoint, settings.notes_model),
            "embeddings": (settings.embedding_endpoint, settings.embedding_model),
            "rerank": (settings.rerank_endpoint, settings.rerank_model),
        }
        endpoint, configured = endpoints[request.kind]
        model = _choose_model(request.model, configured)
        if not endpoint:
            raise ProviderError("The server has no local endpoint for this capability.")
        if request.kind == "notes":
            if not request.records or len(json.dumps(request.records).encode("utf-8")) > 96_000:
                raise ProviderError("Supply a bounded batch of transcript records.")
        elif request.kind == "embeddings":
            if not request.input:
                raise ProviderError("Provide text to embed.")
        elif not request.query or not request.documents:
            raise ProviderError("Provide a query and excerpts to rerank.")

        with self.processing:
            check()
            client = CompatibleProvider(endpoint, local=True)
            try:
                match request.kind:
                    case "notes":
                        data, usage = client.notes(model, request.instructions, request.records, "low")
                        result = {"draft": data}
                    case "embeddings":
                        data, usage = client.embed(request.input, model, settings.dimensions)
                        result = {"data": [{"index": i, "embedding": vector} for i, vector in enumerate(data)]}
                    case "rerank":
                        rows = [{"text": text} for text in request.documents]
                        order, usage = client.rerank(request.query, rows, model)
                        result = {"results": [{"index": index} for index in order]}
                check()
                return {"model": model, "usage": usage, **result}
            finally:
                client.close()

    def transcribe(self, audio: bytes, model: str, check=lambda: None) -> dict:
        import shutil

        if not self.settings.whisper_executable or not self.settings.whisper_model:
            raise ProviderError("The server has no local transcription model.")
        _choose_model(model, Path(self.settings.whisper_model).name)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ProviderError("Install FFmpeg on the inference server.")
        with self.processing, tempfile.TemporaryDirectory(dir=self.settings.data_dir) as temporary:
            check()
            original = Path(temporary) / "input"
            normalized = Path(temporary) / "input.wav"
            original.write_bytes(audio)
            run_process([ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                         "-i", str(original), "-t", "121", "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                         "-c:a", "pcm_s16le", "-y", str(normalized)], check)
            with wave.open(str(normalized)) as stream:
                if stream.getnframes() > 120 * stream.getframerate():
                    raise ProviderError("The server accepts audio chunks of up to 120 seconds.")
            return local_whisper(normalized, self.settings.whisper_executable, self.settings.whisper_model, check)


def create_app(settings: ServerSettings, token: str) -> FastAPI:
    if len(token) < 16 or not token.isascii() or not token.isprintable() or any(char.isspace() for char in token):
        raise ValueError("Use an ASCII server token of at least 16 characters without whitespace.")
    service = InferenceService(settings)

    @asynccontextmanager
    async def lifespan(_app):
        async def purge():
            while True:
                await asyncio.sleep(30)
                service.expire()

        task = asyncio.create_task(purge())
        try:
            yield
        finally:
            task.cancel()
            await run_in_threadpool(service.close)

    app = FastAPI(title="Meeting Recorder Inference", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.add_middleware(RequestLimits, token=token)

    @app.exception_handler(ProviderError)
    async def provider_error(_request, error):
        return JSONResponse({"detail": error_message(error)}, status_code=422)

    @app.get("/v1/health")
    def health():
        return {"status": "ready"}

    @app.get("/v1/capabilities")
    def capabilities():
        return service.capabilities()

    @app.get("/v1/models")
    def models():
        model_ids = sorted({model for values in service.capabilities().values() for model in values})
        return {"object": "list", "data": [{"id": model, "object": "model"} for model in model_ids]}

    @app.post("/v1/jobs", status_code=202)
    def submit(request: JobRequest, idempotency_key: Annotated[str | None, Header()] = None):
        body = request.model_dump_json().encode()
        digest = hashlib.sha256(body).hexdigest()
        identifier = service.submit(request.kind, request.model, lambda check: service.json_job(request, check),
                                    key=idempotency_key, digest=digest, weight=len(body))
        return service.get(identifier)

    async def read_audio(file: UploadFile) -> bytes:
        try:
            data = await file.read(CHUNK_BYTES + 1)
        finally:
            await file.close()
        if not data or len(data) >= CHUNK_BYTES:
            raise HTTPException(413, "Upload audio under 25 MB.")
        return data

    @app.post("/v1/jobs/transcribe", status_code=202)
    async def submit_audio(file: Annotated[UploadFile, File()], model: Annotated[str, Form()] = "",
                           idempotency_key: Annotated[str | None, Header()] = None):
        data = await read_audio(file)
        digest = hashlib.sha256(model.encode() + b"\0" + data).hexdigest()
        identifier = service.submit("transcribe", model, lambda check: service.transcribe(data, model, check),
                                    key=idempotency_key, digest=digest, weight=len(data))
        return service.get(identifier)

    @app.get("/v1/jobs/{job_id}")
    def status(job_id: str):
        return service.get(job_id)

    @app.delete("/v1/jobs/{job_id}")
    def cancel(job_id: str):
        service.cancel(job_id)
        return service.get(job_id)

    @app.post("/v1/audio/transcriptions")
    async def transcription(file: Annotated[UploadFile, File()], model: Annotated[str, Form()] = ""):
        data = await read_audio(file)
        return await run_in_threadpool(service.transcribe, data, model)

    @app.post("/v1/embeddings")
    def embeddings(request: EmbeddingsRequest):
        texts = [request.input] if isinstance(request.input, str) else request.input
        return service.json_job(JobRequest(kind="embeddings", model=request.model, input=texts))

    @app.post("/v1/chat/completions")
    def chat(request: ChatRequest):
        instructions = next((item.content for item in request.messages if item.role == "system"), "")
        text = next((item.content for item in request.messages if item.role == "user"), "")
        try:
            records = json.loads(text)
        except ValueError:
            raise ProviderError("Send transcript records as JSON.") from None
        if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
            raise ProviderError("Send transcript records as a JSON array.")
        result = service.json_job(JobRequest(kind="notes", model=request.model, records=records,
                                             instructions=instructions))
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps(result["draft"])}}],
                "usage": result["usage"], "model": result["model"]}

    @app.post("/v1/rerank")
    def rerank(request: RerankRequest):
        result = service.json_job(JobRequest(kind="rerank", model=request.model, query=request.query,
                                             documents=request.documents))
        if request.top_n:
            result["results"] = result["results"][:request.top_n]
        return result

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token-file", default=os.getenv("MEETING_RECORDER_SERVER_TOKEN_FILE"))
    parser.add_argument("--tls-cert", default=os.getenv("MEETING_RECORDER_SERVER_TLS_CERT"))
    parser.add_argument("--tls-key", default=os.getenv("MEETING_RECORDER_SERVER_TLS_KEY"))
    parser.add_argument("--config", type=Path,
                        default=Path(os.getenv("MEETING_RECORDER_SERVER_CONFIG", "server.json")))
    args = parser.parse_args()
    try:
        loopback = ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback = args.host == "localhost"
    if not args.token_file:
        parser.error("Specify --token-file or MEETING_RECORDER_SERVER_TOKEN_FILE.")
    if bool(args.tls_cert) != bool(args.tls_key) or (not loopback and not args.tls_cert):
        parser.error("Non-loopback access requires --tls-cert and --tls-key.")
    try:
        settings = ServerSettings.model_validate_json(args.config.read_text(encoding="utf-8"))
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
        application = create_app(settings, token)
    except (OSError, ValueError):
        parser.error("The server config or token file is invalid or unavailable.")
    uvicorn.run(application, host=args.host, port=args.port, access_log=False, server_header=False,
                ssl_certfile=args.tls_cert, ssl_keyfile=args.tls_key, limit_concurrency=16)


if __name__ == "__main__":
    main()
