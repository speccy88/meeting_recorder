"""Runner for opt-in speech environments. Invoked outside the desktop Python process."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def parakeet(model_dir: Path, audio: Path) -> dict:
    from parakeet_mlx import from_pretrained

    model = from_pretrained(str(model_dir))
    result = model.transcribe(str(audio))
    segments = [
        {"start_ms": round(sentence.start * 1000), "end_ms": round(sentence.end * 1000),
         "text": sentence.text.strip()}
        for sentence in result.sentences
    ]
    return {"text": result.text, "segments": segments}


def pyannote(model_dir: Path, audio: Path, device: str) -> dict:
    from pyannote.audio import Pipeline

    pipeline = Pipeline.from_pretrained(str(model_dir))
    if device != "cpu":
        import torch

        pipeline.to(torch.device(device))
    result = pipeline(str(audio))
    return {"speakers": [
        {"start_ms": round(turn.start * 1000), "end_ms": round(turn.end * 1000), "speaker": str(speaker)}
        for turn, speaker in result.speaker_diarization
    ]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("parakeet", "pyannote"))
    parser.add_argument("model", type=Path)
    parser.add_argument("audio", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--device", choices=("cpu", "mps", "cuda"), default="cpu")
    options = parser.parse_args()
    if not options.model.is_dir() or not options.audio.is_file():
        parser.error("Local model directory or audio is unavailable.")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    result = (
        parakeet(options.model, options.audio) if options.operation == "parakeet"
        else pyannote(options.model, options.audio, options.device)
    )
    options.output.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
