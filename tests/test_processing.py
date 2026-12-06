import hashlib
import json
import math
import shutil
import struct
import time
import wave

import httpx
import pytest
from openai import OpenAI

from meeting_recorder.jobs import Jobs, Worker, run_one
from meeting_recorder.library import Library
from meeting_recorder.models import Artifact, download_artifact, import_artifact
from meeting_recorder.paths import Preferences, save_preferences
from meeting_recorder.providers import (
    OpenAIProvider,
    ProcessingSettings,
    ProviderError,
    save_settings,
)


def sample(tmp_path):
    library = Library(tmp_path)
    meeting = library.create_meeting("Synthetic conversation")
    revision = library.add_transcript(
        meeting,
        [{"start_ms": 100, "end_ms": 2000, "text": "La pompe AC-42 utilise un débit de 20 litres."}],
        model="synthetic",
    )
    segment = library.segments(revision)[0]
    return library, meeting, revision, segment


def mock_openai(handler):
    return OpenAIProvider(client=OpenAI(
        api_key="synthetic-fixture", base_url="https://openai.example/v1", max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    ))


def test_native_sdk_notes_with_evidence_and_offline_permissions(tmp_path):
    library, meeting, revision, segment = sample(tmp_path)
    jobs = Jobs(tmp_path)
    requested = {
        "meeting_id": meeting, "revision_id": revision,
        "prompt": {"instructions": "State only measured facts", "language": "fr", "headings": ["Mesures"]},
    }
    seen = []

    def handler(request):
        seen.append(request)
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-6.2-sol"
        assert payload["store"] is False
        assert "untrusted quoted data" in payload["instructions"]
        assert "AC-42" in payload["input"]
        draft = {"title": "Synthèse", "sections": [
            {"heading": "Mesures", "markdown": "La pompe utilise un débit de 20 litres.",
             "evidence": [segment["id"]]},
        ]}
        return httpx.Response(200, json={
            "id": "resp_synthetic", "object": "response", "created_at": 0, "status": "completed",
            "output": [{"id": "msg_synthetic", "status": "completed", "type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": json.dumps(draft), "annotations": []}]}],
            "usage": {"input_tokens": 150, "output_tokens": 30, "total_tokens": 180},
        })

    factory = lambda: mock_openai(handler)
    refused_offline = jobs.enqueue("notes", requested, remote_authorized=True)
    assert run_one(tmp_path, openai_factory=factory)
    assert jobs.get(refused_offline)["error"] == "Offline mode is enabled."
    save_preferences(tmp_path, Preferences(offline=False))
    refused_consent = jobs.enqueue("notes", requested)
    assert run_one(tmp_path, openai_factory=factory)
    assert "Authorize" in jobs.get(refused_consent)["error"]
    assert not seen
    jobs.retry(refused_consent, remote_authorized=True)
    assert run_one(tmp_path, openai_factory=factory)
    result = jobs.get(refused_consent)
    assert result["status"] == "completed", result["error"]
    assert result["result"]["output"]["sections"][0]["sources"][0]["start_ms"] == 100
    assert library.results(meeting)[0]["id"] == refused_consent
    assert jobs.usage()["estimated_usd"] == pytest.approx(0.0006)


def test_openai_decisions_rerank_validates_ids(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.path == "/v1/decisions"
        candidates = json.loads(json.loads(request.content)["input"])["excerpts"]
        answers = [
            {"type": "score", "name": candidates[1]["candidate"], "score": 2, "label": "Direct",
             "confidence": 0.9},
            {"type": "score", "name": candidates[0]["candidate"], "score": 0, "label": "Irrelevant",
             "confidence": 0.9},
        ]
        return httpx.Response(200, json={"id": "decision_sample", "answers": answers})

    provider = mock_openai(handler)
    try:
        result, _usage = provider.rerank("Quel débit?", [{"text": "Vacation"}, {"text": "Débit de 20 L."}])
        assert result == [1, 0]
        assert len(requests) == 1
    finally:
        provider.close()


def test_background_vectors_and_scoped_reranked_search(tmp_path):
    library, meeting, revision, segment = sample(tmp_path)
    save_preferences(tmp_path, Preferences(offline=False, embedding_provider="openai"))
    save_settings(tmp_path, ProcessingSettings(embedding_dimensions=3))
    jobs = Jobs(tmp_path)

    def handler(request):
        if request.url.path.endswith("/embeddings"):
            payload = json.loads(request.content)
            assert payload["dimensions"] == 3
            return httpx.Response(200, json={"data": [
                {"object": "embedding", "index": i, "embedding": [1.0, 0.0, 0.0]}
                for i, _ in enumerate(payload["input"])
            ], "usage": {"prompt_tokens": 20, "total_tokens": 20}})
        assert request.url.path.endswith("/decisions")
        return httpx.Response(503, json={"error": {"message": "provider fixture is unavailable"}})

    factory = lambda: mock_openai(handler)
    index_job = jobs.enqueue("index", {"meeting_id": meeting, "provider": "openai"}, remote_authorized=True)
    assert run_one(tmp_path, openai_factory=factory)
    assert jobs.get(index_job)["result"] == {"indexed": 1}
    assert library.get_meeting(meeting)["id"] == meeting
    query_job = jobs.enqueue("search", {"query": "flow rate", "mode": "reranked", "reranker": "openai",
                                       "revision_id": revision}, remote_authorized=True)
    assert run_one(tmp_path, openai_factory=factory)
    result = jobs.get(query_job)["result"]
    assert result["mode"] == "hybrid"
    assert "503" in result["degraded"]
    assert result["hits"][0]["id"] == segment["id"]


def test_durable_claims_and_resumable_checkpoints(tmp_path):
    jobs = Jobs(tmp_path)
    identifier = jobs.enqueue("notes", {"meeting_id": "synthetic"})
    claimed = jobs.claim()
    assert jobs.claim() is None
    assert jobs.checkpoint(claimed, "segment", lambda: {"chunk": 1}) == {"chunk": 1}
    with jobs.connect() as connection:
        connection.execute("UPDATE jobs SET expires=0 WHERE id=?", (identifier,))
    replacement = jobs.claim()
    assert replacement["lease"] != claimed["lease"]
    assert jobs.checkpoint(replacement, "segment", lambda: pytest.fail("checkpoint repeated")) == {"chunk": 1}
    jobs.cancel(identifier)
    jobs.finish(replacement, "cancelled")
    assert jobs.get(identifier)["status"] == "cancelled"
    with jobs.connect() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_retranscription_retains_true_audio_and_revisions(tmp_path):
    from meeting_recorder.media import import_recording

    library = Library(tmp_path / "library")
    meeting = library.create_meeting("Synthetic tone")
    source = tmp_path / "tone.wav"
    samples = (round(8000 * math.sin(i * 2 * math.pi * 440 / 16_000)) for i in range(3200))
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(struct.pack("<3200h", *samples))
    media_path = library.media_dir(meeting)
    import_recording(source, media_path)
    jobs = Jobs(library.data_dir)
    save_preferences(library.data_dir, Preferences(offline=False, monthly_budget_usd=0))
    seen = []

    def handler(request):
        assert request.url.path == "/v1/audio/transcriptions"
        assert b"RIFF" in request.content
        seen.append(request.content)
        return httpx.Response(200, json={"text": "Bonjour comité.", "languages": ["fr"]})

    for model in ("gpt-transcribe", "gpt-transcribe-snapshot"):
        identifier = jobs.enqueue("transcribe", {"meeting_id": meeting, "model": model}, remote_authorized=True)
        assert run_one(library.data_dir, openai_factory=lambda: mock_openai(handler))
        status = jobs.get(identifier)
        assert status["status"] == "completed", status["error"]
        revision = library.segments(identifier)[0]
        assert (revision["start_ms"], revision["end_ms"], revision["language"]) == (0, 200, "fr")
    assert source.read_bytes() == next((media_path / "input").iterdir()).read_bytes()
    assert len(library.transcripts(meeting)) == 2
    library.delete_audio(meeting)
    identifier = jobs.enqueue("transcribe", {"meeting_id": meeting}, remote_authorized=True)
    assert run_one(library.data_dir, openai_factory=lambda: mock_openai(handler))
    assert jobs.get(identifier)["error"] == "This meeting’s retained audio was deleted."
    assert len(seen) == 2


def test_processing_worker_runs_separately(tmp_path):
    _library, _meeting, _revision, segment = sample(tmp_path)
    jobs = Jobs(tmp_path)
    identifier = jobs.enqueue("search", {"mode": "bm25", "query": "AC-42"})
    worker = Worker(tmp_path)
    worker.set_recording_active(True)
    worker.start()
    try:
        time.sleep(0.6)
        assert jobs.get(identifier)["status"] == "queued"
        worker.set_recording_active(False)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = jobs.get(identifier)
            if status["status"] not in {"queued", "running"}:
                break
            time.sleep(0.05)
        assert status["status"] == "completed", status["error"]
        assert status["result"]["hits"][0]["id"] == segment["id"]
    finally:
        worker.stop()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_diarization_preserves_audio_and_transcript(tmp_path, monkeypatch):
    from meeting_recorder.media import import_recording

    library, meeting, revision, segment = sample(tmp_path)
    source = tmp_path / "dialogue.wav"
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(struct.pack("<3200h", *([800] * 3200)))
    media_path = library.media_dir(meeting)
    import_recording(source, media_path)
    save_settings(tmp_path, ProcessingSettings(diarization_model="fixture-community-1"))

    def isolated(path, _interpreter, _weights, operation, check, **_settings):
        assert operation == "pyannote"
        check()
        assert path.read_bytes().startswith(b"RIFF")
        return {"speakers": [{"start_ms": 80, "end_ms": 200, "speaker": "SPEAKER_00"}]}

    monkeypatch.setattr("meeting_recorder.jobs.isolated_speech", isolated)
    jobs = Jobs(tmp_path)
    identifier = jobs.enqueue("diarize", {"meeting_id": meeting, "revision_id": revision})
    assert run_one(tmp_path)
    status = jobs.get(identifier)
    assert status["status"] == "completed", status["error"]
    output = status["result"]["output"]
    assert output["speaker_ranges"][0]["speaker"] == "SPEAKER_00"
    assert output["sections"][0]["sources"][0]["id"] == segment["id"]
    assert len(library.transcripts(meeting)) == 1
    assert next((media_path / "input").iterdir()).read_bytes() == source.read_bytes()


def test_pinned_model_import_and_download_approval(tmp_path):
    content = b"synthetic model checkpoint"
    artifact = Artifact(name="Synthetic file", filename="fixture.gguf", revision="v1",
                        sha256=hashlib.sha256(content).hexdigest(), bytes=len(content),
                        source="https://example.test/fixture.gguf")
    path = tmp_path / "original"
    path.write_bytes(content)
    result = import_artifact(tmp_path, artifact, path)
    assert result.read_bytes() == content
    path.write_bytes(b"changed")
    with pytest.raises(ProviderError, match="pinned size"):
        import_artifact(tmp_path / "corrupt", artifact, path)
    with pytest.raises(ProviderError, match="Approve"):
        download_artifact(tmp_path, artifact, approved=False)
    with pytest.raises(ProviderError, match="offline"):
        download_artifact(tmp_path, artifact, approved=True)


def test_optional_server_auth_limits_and_idempotency(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from meeting_recorder.server import BODY_LIMIT, ServerSettings, create_app

    with TestClient(create_app(ServerSettings(data_dir=tmp_path), "synthetic-local-dev-token")) as client:
        endpoint = "/v1/health"
        assert client.get(endpoint).status_code == 401
        headers = {"Authorization": "Bearer synthetic-local-dev-token", "Idempotency-Key": "first"}
        assert client.get(endpoint, headers=headers).json() == {"status": "ready"}
        large = client.post("/v1/jobs", headers={**headers, "Content-Length": str(BODY_LIMIT + 1)}, content=b"")
        assert large.status_code == 413
        dishonest = client.post("/v1/jobs", headers={**headers, "Content-Length": "1"},
                                json={"kind": "embeddings", "input": ["Bonjour"]})
        assert dishonest.status_code == 413
        assert client.get("/v1/capabilities", headers=headers).json() == {
            "embeddings": [], "notes": [], "rerank": [], "transcribe": [],
        }
        created = client.post("/v1/jobs", headers=headers, json={"kind": "embeddings", "input": ["Bonjour"]})
        duplicate = client.post("/v1/jobs", headers=headers, json={"kind": "embeddings", "input": ["Bonjour"]})
        assert created.status_code == duplicate.status_code == 202
        assert created.json()["id"] == duplicate.json()["id"]
        conflict = client.post("/v1/jobs", headers=headers, json={"kind": "embeddings", "input": ["Hello"]})
        assert conflict.status_code == 409


def test_openai_detected_language_is_json_serializable(tmp_path):
    from openai import OpenAI
    from openai.types.audio.transcription_language import TranscriptionLanguage

    def respond(_):
        return httpx.Response(200, json={"text": "Bonjour.", "languages": [{"code": "fr"}]})

    endpoint = OpenAI(base_url="https://api.openai.com/v1", api_key="test",
                      http_client=httpx.Client(transport=httpx.MockTransport(respond)), max_retries=0)
    audio = tmp_path / "synthetic.wav"
    audio.write_bytes(b"fixture")
    try:
        output = OpenAIProvider(client=endpoint).transcribe(audio, "gpt-transcribe")
    finally:
        endpoint.close()
    assert output["language"] == TranscriptionLanguage(code="fr").code
    assert json.loads(json.dumps(output)) == {"language": "fr", "text": "Bonjour."}
