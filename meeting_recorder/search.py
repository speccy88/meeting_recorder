"""Keyword and vector search over scoped, timestamped transcript segments."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import struct
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import apsw

from .library import Library, dumps, rows

LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EmbeddingSpace:
    provider: str
    model: str
    revision: str
    dimensions: int

    def __post_init__(self):
        if not self.provider or not self.model or not self.revision:
            raise ValueError("An embedding space requires provider, model, and revision")
        if not 0 < self.dimensions <= 8192:
            raise ValueError("Unsupported embedding dimensions")

    @property
    def id(self) -> str:
        return hashlib.sha256(dumps(asdict(self)).encode("utf-8")).hexdigest()


def _serialize(values, dimensions: int) -> bytes:
    vector = tuple(float(element) for element in values)
    if len(vector) != dimensions:
        raise ValueError("Vector dimensions do not match the embedding model")
    if not all(math.isfinite(value) for value in vector) or not any(vector):
        raise ValueError("Invalid or zero-length vector")
    magnitude = math.hypot(*vector)
    return struct.pack(f"<{dimensions}f", *(value / magnitude for value in vector))


def _load_vec(connection):
    """Allow extension loading only for the bundled sqlite-vec library."""
    packaged = (
        Path(__file__).resolve().parent
        / "native"
        / ("vec0.dll" if sys.platform == "win32" else "vec0.dylib" if sys.platform == "darwin" else "vec0.so")
    )
    if packaged.is_file():
        extension = packaged
    else:
        try:
            import sqlite_vec
        except ImportError as error:
            raise RuntimeError("The sqlite-vec extension is unavailable") from error
        extension = Path(sqlite_vec.loadable_path())
    connection.enable_load_extension(True)
    try:
        connection.load_extension(os.fspath(extension), "sqlite3_vec_init")
    except apsw.Error as error:
        raise RuntimeError("The sqlite-vec extension could not be loaded") from error
    finally:
        connection.enable_load_extension(False)


class Search:
    def __init__(self, library: Library):
        self.library = library

    def index_pending(self, space: EmbeddingSpace, embed, *, limit: int = 16, meeting_ids=None) -> int:
        """Index a resumable batch, reusing identical text in the exact same model space."""
        limit = max(1, min(int(limit), 256))
        parameters = [space.id]
        if meeting_ids is not None:
            ids = list(dict.fromkeys(meeting_ids))
            if not ids:
                return 0
            scope = " AND r.meeting_id IN (" + ",".join("?" for _ in ids) + ")"
            parameters.extend(ids)
        else:
            scope = ""
        with self.library.connect() as connection:
            pending = rows(
                connection.execute(
                    f"""
                SELECT s.id, s.text, s.content_hash,
                  (SELECT vector FROM embeddings e
                   WHERE e.space_id=? AND e.content_hash=s.content_hash LIMIT 1) AS cached
                FROM segments s JOIN revisions r ON r.id=s.revision_id
                JOIN meetings m ON m.id=r.meeting_id
                WHERE m.deleted_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM embeddings e WHERE e.space_id=? AND e.segment_id=s.id)
                {scope}
                ORDER BY r.created_at DESC,s.ordinal,s.id LIMIT ?
            """,
                    [space.id, *parameters, limit],
                )
            )
        if not pending:
            return 0
        cache = {item["content_hash"]: item["cached"] for item in pending if item["cached"]}
        missing = {
            item["content_hash"]: item["text"] for item in pending if item["content_hash"] not in cache
        }
        if missing:
            generated = list(embed(list(missing.values())))
            if len(generated) != len(missing):
                raise ValueError("Embedding provider returned an unexpected batch size")
            cache.update(
                (digest, _serialize(vector, space.dimensions))
                for digest, vector in zip(missing, generated, strict=True)
            )
        with self.library.connect() as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO embedding_spaces VALUES (?,?,?,?,?)",
                (space.id, space.provider, space.model, space.revision, space.dimensions),
            )
            before = connection.total_changes()
            connection.executemany(
                """
                INSERT OR IGNORE INTO embeddings(space_id,segment_id,content_hash,vector)
                SELECT ?,s.id,s.content_hash,? FROM segments s
                JOIN revisions r ON r.id=s.revision_id JOIN meetings m ON m.id=r.meeting_id
                WHERE s.id=? AND s.content_hash=? AND m.deleted_at IS NULL
            """,
                [
                    (space.id, cache[item["content_hash"]], item["id"], item["content_hash"])
                    for item in pending
                ],
            )
            return connection.total_changes() - before

    def coverage(self, space: EmbeddingSpace, *, meeting_id: str | None = None) -> tuple[int, int]:
        with self.library.connect() as connection:
            return connection.execute(
                """
                SELECT count(e.segment_id),count(s.id) FROM segments s
                JOIN revisions r ON r.id=s.revision_id JOIN meetings m ON m.id=r.meeting_id
                LEFT JOIN embeddings e ON e.segment_id=s.id AND e.space_id=?
                WHERE m.deleted_at IS NULL AND (? IS NULL OR m.id=?)
            """,
                (space.id, meeting_id, meeting_id),
            ).get

    def search(
        self,
        query: str,
        mode: str = "bm25",
        *,
        meeting_id: str | None = None,
        revision_id: str | None = None,
        embedding=None,
        space: EmbeddingSpace | None = None,
        limit: int = 20,
        rerank=None,
    ) -> list[dict]:
        """Apply the selected scope before ranking and return citation-ready records."""
        mode = mode.lower()
        if mode not in {"bm25", "vector", "hybrid", "reranked"}:
            raise ValueError("Unknown retrieval mode")
        query = query.strip()
        if not query:
            return []
        limit = max(1, min(int(limit), 100))
        tokens = re.findall(r"\w+", query, re.UNICODE)[:64]
        match = " OR ".join('"' + token + '"' for token in tokens)
        predicate = """m.deleted_at IS NULL
            AND (:meeting IS NULL OR m.id=:meeting)
            AND ((:revision IS NOT NULL AND r.id=:revision)
                OR (:revision IS NULL AND r.id=(
                    SELECT latest.id FROM revisions latest WHERE latest.meeting_id=m.id
                    ORDER BY latest.created_at DESC,latest.id LIMIT 1)))"""
        columns = "s.*,r.meeting_id,m.title AS meeting_title"
        parameters = {
            "meeting": meeting_id,
            "revision": revision_id,
            "match": match,
            "raw": query,
            "limit": max(limit, 50) if mode in {"hybrid", "reranked"} else limit,
        }
        keywords = []
        vectors = []
        with self.library.connect() as connection:
            if mode != "vector" and tokens:
                keywords = rows(
                    connection.execute(
                        f"""
                    SELECT {columns},bm25(transcript_fts) AS rank_score
                    FROM transcript_fts
                    JOIN segments s ON s.rowid=transcript_fts.rowid
                    JOIN revisions r ON r.id=s.revision_id JOIN meetings m ON m.id=r.meeting_id
                    WHERE transcript_fts MATCH :match AND {predicate}
                    ORDER BY CASE WHEN instr(lower(s.text),lower(:raw))>0 THEN 0 ELSE 1 END,
                             rank_score,s.id LIMIT :limit
                """,
                        parameters,
                    )
                )
            if mode != "bm25" and embedding is not None and space is not None:
                try:
                    _load_vec(connection)
                except RuntimeError:
                    if mode == "vector":
                        raise
                else:
                    vectors = rows(
                        connection.execute(
                            f"""
                        SELECT {columns},vec_distance_cosine(e.vector,:vector) AS rank_score
                        FROM embeddings e JOIN segments s ON s.id=e.segment_id
                        JOIN revisions r ON r.id=s.revision_id JOIN meetings m ON m.id=r.meeting_id
                        WHERE e.space_id=:space AND e.content_hash=s.content_hash AND {predicate}
                        ORDER BY rank_score,s.id LIMIT :limit
                    """,
                            {
                                **parameters,
                                "space": space.id,
                                "vector": _serialize(embedding, space.dimensions),
                            },
                        )
                    )
        if mode == "bm25":
            return keywords
        if mode == "vector":
            return vectors
        scores = {}
        candidates = {}
        for result_list in (keywords, vectors):
            for position, result in enumerate(result_list, start=1):
                identifier = result["id"]
                candidates[identifier] = result
                scores[identifier] = scores.get(identifier, 0.0) + 1 / (60 + position)
        ranked = [
            {**candidates[identifier], "rank_score": scores[identifier]}
            for identifier in sorted(scores, key=lambda identifier: (-scores[identifier], identifier))
        ]
        if mode == "reranked" and rerank and ranked:
            top = ranked[:20]
            try:
                scores_by_id = rerank(query, top)
                if set(scores_by_id) != {result["id"] for result in top}:
                    raise ValueError("Reranker returned unexpected candidate IDs")
                if not all(math.isfinite(float(score)) for score in scores_by_id.values()):
                    raise ValueError("Reranker returned an invalid score")
                top = sorted(top, key=lambda result: -float(scores_by_id[result["id"]]))
                ranked = [
                    {**result, "rerank_score": float(scores_by_id[result["id"]])} for result in top
                ] + ranked[len(top) :]
            except Exception as error:  # noqa: BLE001 - provider callbacks may fail independently.
                # Keep the independently calculated hybrid result on provider failure.
                LOG.debug("Using hybrid retrieval after reranker failure (%s)", type(error).__name__)
        return ranked[:limit]
