"""Measure SQLite storage and retrieval without downloading an embedding model."""

import argparse
import json
import platform
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from meeting_recorder.library import Library
from meeting_recorder.search import EmbeddingSpace, Search


def benchmark(segment_count: int, query_count: int) -> dict:
    dimension = 1024
    generator = np.random.default_rng(486)
    with TemporaryDirectory(prefix="meeting-recorder-benchmark-") as directory:
        library = Library(Path(directory))
        meeting = library.create_meeting("Synthetic bilingual library")
        library.add_transcript(meeting, [
            {"start_ms": index * 2500, "end_ms": index * 2500 + 2200,
             "text": f"Pompe AC-{index % 97}: débit et consommation. Facilities team checks pump energy use. "
                     f"Sample {index}"}
            for index in range(segment_count)
        ], model="synthetic")
        search = Search(library)
        space = EmbeddingSpace("synthetic", "fixture", "1", dimension)

        def embeddings(texts):
            return generator.standard_normal((len(texts), dimension)).tolist()

        start = perf_counter()
        while search.index_pending(space, embeddings, limit=256):
            pass
        indexing_s = perf_counter() - start
        query = generator.standard_normal(dimension)
        timings = {}
        for mode in ("bm25", "vector", "hybrid"):
            samples = []
            for index in range(query_count):
                start = perf_counter()
                hits = search.search(f"consommation AC-{index % 97}", mode, embedding=query, space=space, limit=20)
                if len(hits) != 20:
                    raise RuntimeError("The expected top 20 candidates were not returned")
                samples.append(1000 * (perf_counter() - start))
            timings[mode] = {"median": round(median(samples), 2), "p95": round(quantiles(samples, n=100)[94], 2)}
    return {
        "platform": platform.platform(), "fixture_segments": segment_count, "vector_dimensions": dimension,
        "queries_per_mode": query_count, "synthetic_indexing_seconds": round(indexing_s, 3),
        "sqlite_search_ms": timings,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--segments", type=int, default=2500)
    parser.add_argument("--queries", type=int, default=30)
    args = parser.parse_args()
    if args.segments < 20 or args.queries < 20:
        parser.error("Provide at least 20 segments and 20 queries.")
    print(json.dumps(benchmark(args.segments, args.queries), indent=2))


if __name__ == "__main__":
    main()
