"""Measure local SQLite retrieval on a repeatable, generated library."""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import tempfile
import time
from pathlib import Path

from meeting_recorder.library import Library
from meeting_recorder.search import EmbeddingSpace, Search

LABELS = [
    ("compressor", "compresseur"),
    ("pump", "pompe"),
    ("motor", "moteur"),
    ("pressure", "pression"),
]


def fixture_vector(text, dimensions):
    position = next((index for index, terms in enumerate(LABELS) if any(term in text for term in terms)), 0)
    return [1 if index == position else 0 for index in range(dimensions)]


def run(records: int, repetitions: int, dimensions: int):
    with tempfile.TemporaryDirectory(prefix="meeting-benchmark-") as folder:
        library = Library(Path(folder))
        half = records // 2
        for language, count in ((0, half), (1, records - half)):
            meeting = library.create_meeting(f"Generated meeting {language + 1}")
            segments = [
                {"start_ms": index * 2_000, "end_ms": (index + 1) * 2_000,
                 "text": f"{LABELS[index % len(LABELS)][language]} | EQ-{index:06d} | synthetic fixture"}
                for index in range(count)
            ]
            library.add_transcript(meeting, segments, model="generated")
        search = Search(library)
        space = EmbeddingSpace("fixture", "four-concept", f"benchmark-v1-{dimensions}", dimensions)
        started = time.perf_counter()
        inserted = 0
        while count := search.index_pending(
            space, lambda texts: [fixture_vector(text, dimensions) for text in texts], limit=128
        ):
            inserted += count
        elapsed = time.perf_counter() - started

        latency = {}
        for mode in ("bm25", "vector", "hybrid"):
            samples = []
            for _ in range(repetitions):
                started = time.perf_counter()
                hits = search.search("compresseur", mode, embedding=fixture_vector("compresseur", dimensions),
                                     space=space, limit=10)
                assert len(hits) == 10
                samples.append(1000 * (time.perf_counter() - started))
            latency[mode] = {
                "median_ms": round(statistics.median(samples), 2),
                "p95_ms": round(statistics.quantiles(samples, n=20, method="inclusive")[-1], 2),
            }
        return {"platform": platform.platform(), "records": records, "dimensions": dimensions, "indexed": inserted,
                "index_seconds": round(elapsed, 3), "latency": latency}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=int, default=4_000)
    parser.add_argument("--repetitions", type=int, default=25)
    parser.add_argument("--dimensions", type=int, default=512)
    args = parser.parse_args()
    if args.records < 100 or args.repetitions < 2 or args.dimensions < 4:
        parser.error("Use at least 100 records, 2 repetitions, and 4 dimensions.")
    print(json.dumps(run(args.records, args.repetitions, args.dimensions), indent=2))


if __name__ == "__main__":
    main()
