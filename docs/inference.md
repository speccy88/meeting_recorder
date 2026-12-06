# Optional inference providers

The desktop works in offline mode and has no model downloads at installation. Use Settings to select a provider. Recordings and prompts go to a remote provider only when that processing request is approved. Local engines use the retained original tracks through the separate processing worker.

## OpenAI

Store the key with the desktop Settings or with `uv run meeting-recorder credential openai`. Enable online processing, then select OpenAI and authorize the request. File transcription defaults to `gpt-transcribe`. Notes and questions default to `gpt-6.2-sol`. OpenAI embeddings and Decisions reranking can be enabled independently. Background remote indexing requires authorization for each meeting. Configure the monthly budget and a dated CAD rate in Settings. The usage record shows estimates, including reserved amounts when request completion is ambiguous.

## Buffered captions, spoken notes, and translation

Use **Start with OpenAI** in the recording view to authorize buffered captions. A separate worker sends completed WAV segments and preserves any text already received if the stream stops early. The result is a separate transcript revision. **Speak** reads a generated result with the operating system's installed speech engine.

Install the Realtime extra for translation of retained audio through the CLI. This example streams up to 60 seconds with an explicit authorization and writes translated speech to a separate WAV file:

```sh
uv run --extra realtime meeting-recorder translate MEETING_ID --language fr --limit-seconds 60 --audio-output translated.wav --authorize-remote
```

The command prints translated text and estimates usage. It processes retained audio. The desktop recording view uses buffered transcription.

## whisper.cpp and llama.cpp

Build or install a matching release of [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and [llama.cpp](https://github.com/ggml-org/llama.cpp). Supply the full path to `whisper-cli` and a multilingual local Whisper model in the advanced processing settings. Keep speech and language model files outside the application bundle.

Run a loopback llama.cpp server for each role using a locally installed GGUF. For example, start text embeddings with:

```sh
llama-server --host 127.0.0.1 --port 8081 --embedding --model /models/qwen3-embedding-0.6b.gguf
```

Use `http://127.0.0.1:8081` as the embedding URL and record the exact weights revision. Qwen3-Embedding-0.6B uses 1024 dimensions. For local notes, configure a text generation endpoint and select the model it serves. For local reranking, configure a compatible endpoint started with `--reranking`. Check [llama.cpp server flags and model support](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) for the pinned release.

For an explicit, verified artifact installation, prepare a JSON manifest with `name`, `filename`, `revision`, `sha256`, `bytes`, `source`, `license`, and optional `executable`. Record the source revision and obtain the checksum independently of the downloaded file. Use `uv run python -m meeting_recorder.models import manifest.json /path/to/file` to import an existing file. Use `download manifest.json --approve` for an HTTPS download when online processing is enabled. Incomplete downloads can resume when the source supports ranges.

## Parakeet and speaker diarization

Use a separate Python environment per engine. These commands opt into installing the large runtime dependencies. Approve and provision the model snapshot separately before running the job.

```sh
uv venv --python 3.13 .venv-parakeet
uv pip install --python .venv-parakeet/bin/python parakeet-mlx==0.8.0
uv venv --python 3.13 .venv-diarization
uv pip install --python .venv-diarization/bin/python pyannote.audio==4.2.0
```

- On Apple Silicon, set `parakeet_python` to the Parakeet venv Python and `parakeet_model` to a local [Parakeet v3 MLX snapshot](https://huggingface.co/mlx-community/parakeet-tdt-0.6b-v3) containing `config.json` and `model.safetensors`. Select the `parakeet` transcription provider. Record the snapshot revision with your model files.
- For speaker analysis, obtain a local [pyannote Community-1 snapshot](https://huggingface.co/pyannote/speaker-diarization-community-1) under its access terms. Set `diarization_python` to the other venv Python and `diarization_model` to the full snapshot directory. Use `cpu` to establish a baseline before changing `diarization_device`. The result lists speaker turns per audio track with references to overlapping transcript segments.

The standalone runner accepts `parakeet|pyannote MODEL_DIR AUDIO OUTPUT_JSON`, with optional `--device cpu|mps|cuda` for pyannote. Invoke it with that engine's venv Python and the provided `meeting_recorder/speech_worker.py` file. It uses local model files and disables Hugging Face downloads and pyannote telemetry. Supply the venv executable under `Scripts/python.exe` on Windows when applicable.

## Self-hosted FastAPI

Install the server extra and FFmpeg. Save a local configuration file using the fields `data_dir`, `whisper_executable`, `whisper_model`, `notes_endpoint`, `notes_model`, `embedding_endpoint`, `embedding_model`, `dimensions`, `rerank_endpoint`, and `rerank_model` as appropriate. Inference endpoints in the server configuration must be loopback addresses. Supply an independently generated token in a protected file.

```sh
uv run --extra server python -m meeting_recorder.server --config server.json --token-file /path/to/token
```

The server binds to loopback, requires a bearer token on every endpoint, and exposes health, capabilities, model listing, bounded uploads, and job submission, status, and cancellation. Temporary jobs expire. Add TLS certificate and key paths for non-loopback operation or place the loopback service behind an authenticated private HTTPS route. Set the desktop's remote provider URL and remote credential when connecting to an approved server.

The Dockerfile uses the same entry point, defaults to a non-root user, and expects configuration, token, and TLS files mounted at runtime. Add model and executable mounts as needed. Docker images, local model accuracy, and accelerator performance need validation on their deployment hardware.

## Retrieval benchmark

Run `uv run python scripts/benchmark_retrieval.py`. On Apple M2, this fixture indexed 2,500 bilingual transcript segments with synthetic 1024-dimensional vectors in 0.48 seconds. Across 30 top-20 queries per mode, BM25 took 3.44 ms median and 3.89 ms p95, vector search took 10.62 ms and 16.30 ms, and hybrid took 14.08 ms and 16.60 ms. These timings cover SQLite search and fixture indexing. They exclude model inference and retrieval accuracy.
