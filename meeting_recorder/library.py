"""Persistent meeting data and immutable transcript and prompt revisions."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from uuid import uuid4

import apsw

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, audio_deleted_at TEXT, deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS revisions (
    id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES meetings(id),
    parent_id TEXT REFERENCES revisions(id) DEFERRABLE INITIALLY DEFERRED,
    kind TEXT NOT NULL, model TEXT NOT NULL, settings TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS revisions_meeting ON revisions(meeting_id, created_at);
CREATE TABLE IF NOT EXISTS segments (
    id TEXT NOT NULL UNIQUE, revision_id TEXT NOT NULL REFERENCES revisions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, start_ms INTEGER NOT NULL CHECK(start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK(end_ms >= start_ms), text TEXT NOT NULL,
    track TEXT NOT NULL, language TEXT, content_hash TEXT NOT NULL,
    UNIQUE(revision_id, ordinal)
);
CREATE VIRTUAL TABLE IF NOT EXISTS transcript_fts USING fts5(
    text, content='segments', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS segment_insert AFTER INSERT ON segments BEGIN
    INSERT INTO transcript_fts (rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS segment_delete AFTER DELETE ON segments BEGIN
    INSERT INTO transcript_fts (transcript_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TABLE IF NOT EXISTS prompt_revisions (
    id TEXT PRIMARY KEY, prompt_id TEXT NOT NULL,
    parent_id TEXT REFERENCES prompt_revisions(id) DEFERRABLE INITIALLY DEFERRED,
    name TEXT NOT NULL, instructions TEXT NOT NULL, headings TEXT NOT NULL,
    language TEXT NOT NULL, example TEXT NOT NULL, created_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS prompts_by_id ON prompt_revisions(prompt_id, created_at);
CREATE TABLE IF NOT EXISTS results (
    id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES meetings(id),
    revision_id TEXT NOT NULL REFERENCES revisions(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL, model TEXT NOT NULL, output TEXT NOT NULL, question TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS embedding_spaces (
    id TEXT PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
    revision TEXT NOT NULL, dimensions INTEGER NOT NULL CHECK(dimensions > 0 AND dimensions <= 8192)
);
CREATE TABLE IF NOT EXISTS embeddings (
    space_id TEXT NOT NULL REFERENCES embedding_spaces(id),
    segment_id TEXT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL, vector BLOB NOT NULL,
    PRIMARY KEY(space_id, segment_id)
);
CREATE INDEX IF NOT EXISTS embeddings_content ON embeddings(space_id, content_hash);
"""

PORTABLE_TABLES = (
    "meetings",
    "revisions",
    "segments",
    "prompt_revisions",
    "results",
    "embedding_spaces",
    "embeddings",
)

DEFAULT_PROMPTS = (
    (
        "00000000000000000000000000000001",
        "General meeting",
        "Summarize the discussion and extract only decisions and commitments stated in the transcript.",
        ["Summary", "Decisions", "Action items", "Open questions"],
    ),
    (
        "00000000000000000000000000000002",
        "Clinical visit",
        "Draft an editable visit note. Record only the history, observations, assessment, and plan stated in the transcript. Mark absent information as undocumented.",
        ["Reason for visit", "History and observations", "Assessment discussed", "Plan and follow-up"],
    ),
    (
        "00000000000000000000000000000003",
        "Energy committee",
        "Preserve equipment identifiers, measurements and units. Extract explicit decisions, owners and deadlines. Mark missing details as undocumented.",
        ["Discussion", "Energy metrics and equipment", "Decisions", "Actions and follow-up"],
    ),
)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def dumps(value) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def content_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def valid_id(value: str) -> bool:
    return bool(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value))


def rows(cursor) -> list[dict]:
    first = next(cursor, None)
    if first is None:
        return []
    columns = tuple(column[0] for column in cursor.get_description())
    return [dict(zip(columns, record, strict=True)) for record in chain((first,), cursor)]


def row(connection, sql, parameters=()) -> dict | None:
    records = rows(connection.execute(sql, parameters))
    return records[0] if records else None


def _settings(record: dict, *columns: str) -> dict:
    for column in columns:
        record[column] = json.loads(record[column])
    return record


class Library:
    """SQLite transactions are process-local and may be opened by separate workers."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db_path = self.data_dir / "library.sqlite3"
        self.recordings_dir = self.data_dir / "recordings"
        self.slides_root = self.data_dir / "slides"
        self.recordings_dir.mkdir(mode=0o700, exist_ok=True)
        self.slides_root.mkdir(mode=0o700, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            version = connection.pragma("user_version")
            if version not in (0, SCHEMA_VERSION):
                raise ValueError(f"Unsupported library schema version: {version}")
            if version == 0:
                with connection:
                    connection.execute(SCHEMA)
                    connection.pragma("user_version", SCHEMA_VERSION)
                    self._seed_prompts(connection)

    @contextmanager
    def connect(self):
        connection = apsw.Connection(str(self.db_path))
        try:
            connection.set_busy_timeout(5000)
            connection.pragma("foreign_keys", True)
            connection.pragma("synchronous", "FULL")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def write(self):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if not connection.get_autocommit():
                    connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _seed_prompts(connection):
        connection.executemany(
            """INSERT OR IGNORE INTO prompt_revisions
               (id,prompt_id,name,instructions,headings,language,example,created_at)
               VALUES (?,?,?,?,?,'en','','1970-01-01T00:00:00.000000+00:00')""",
            [
                (identifier, identifier, name, instructions, dumps(headings))
                for identifier, name, instructions, headings in DEFAULT_PROMPTS
            ],
        )

    def create_meeting(self, title: str) -> str:
        identifier = uuid4().hex
        stamp = now()
        with self.write() as connection:
            connection.execute(
                "INSERT INTO meetings (id,title,created_at,updated_at) VALUES (?,?,?,?)",
                (identifier, str(title).strip() or "Untitled meeting", stamp, stamp),
            )
        return identifier

    def meetings(self) -> list[dict]:
        with self.connect() as connection:
            return rows(
                connection.execute(
                    """SELECT *, audio_deleted_at IS NOT NULL AS audio_deleted
                   FROM meetings WHERE deleted_at IS NULL ORDER BY created_at DESC, id"""
                )
            )

    def get_meeting(self, meeting_id: str) -> dict:
        with self.connect() as connection:
            result = row(
                connection,
                """
                SELECT *, audio_deleted_at IS NOT NULL AS audio_deleted
                FROM meetings WHERE id=?
            """,
                (meeting_id,),
            )
        if result is None or result["deleted_at"]:
            raise KeyError(meeting_id)
        return result

    def rename_meeting(self, meeting_id: str, title: str) -> None:
        self.get_meeting(meeting_id)
        title = str(title).strip()
        if not title:
            raise ValueError("A meeting title is required")
        with self.connect() as connection:
            connection.execute(
                "UPDATE meetings SET title=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (title, now(), meeting_id),
            )

    def media_dir(self, meeting_id: str) -> Path:
        if not valid_id(meeting_id):
            raise ValueError("Invalid meeting identifier")
        return self.recordings_dir / meeting_id

    def slides_dir(self, meeting_id: str) -> Path:
        if not valid_id(meeting_id):
            raise ValueError("Invalid meeting identifier")
        return self.slides_root / meeting_id

    def delete_audio(self, meeting_id: str) -> None:
        self.get_meeting(meeting_id)
        with self.connect() as connection:
            connection.execute(
                "UPDATE meetings SET audio_deleted_at=coalesce(audio_deleted_at,?) WHERE id=?",
                (now(), meeting_id),
            )
        self.purge_deleted_audio((meeting_id,))

    def delete_meeting(self, meeting_id: str) -> None:
        with self.write() as connection:
            if not row(connection, "SELECT id FROM meetings WHERE id=?", (meeting_id,)):
                raise KeyError(meeting_id)
            stamp = now()
            connection.execute(
                """UPDATE meetings SET deleted_at=coalesce(deleted_at,?),
                   audio_deleted_at=coalesce(audio_deleted_at,?) WHERE id=?""",
                (stamp, stamp, meeting_id),
            )
            connection.execute("DELETE FROM revisions WHERE meeting_id=?", (meeting_id,))
        self.purge_deleted_audio((meeting_id,))

    def purge_deleted_audio(self, meeting_ids=None) -> None:
        from .media import clear_cache

        requested = set(meeting_ids) if meeting_ids is not None else None
        with self.connect() as connection:
            tombstones = list(
                connection.execute("SELECT id,deleted_at FROM meetings WHERE audio_deleted_at IS NOT NULL")
            )
        for meeting_id, deleted_at in tombstones:
            if requested is not None and meeting_id not in requested:
                continue
            self._purge_directory(self.media_dir(meeting_id))
            clear_cache(self.media_dir(meeting_id))
            if deleted_at:
                self._purge_directory(self.slides_dir(meeting_id))

    @staticmethod
    def _purge_directory(path: Path) -> None:
        try:
            if path.is_symlink():
                path.unlink()
            else:
                shutil.rmtree(path)
        except FileNotFoundError:
            pass

    def add_transcript(
        self,
        meeting_id: str,
        segments,
        *,
        model: str,
        settings=None,
        parent_id: str | None = None,
        kind: str = "original",
        revision_id: str | None = None,
    ) -> str:
        identifier = revision_id or uuid4().hex
        if not valid_id(identifier):
            raise ValueError("Invalid transcript identifier")
        if kind not in {"original", "edited"}:
            raise ValueError("Unsupported transcript revision kind")
        if kind == "edited" and not parent_id:
            raise ValueError("An edit must refer to its source transcript")
        prepared = []
        stored_settings = dict(settings or {})
        speakers = {}
        for ordinal, segment in enumerate(segments):
            if hasattr(segment, "model_dump"):
                segment = segment.model_dump()
            start = int(segment["start_ms"])
            end = int(segment["end_ms"])
            body = str(segment["text"]).strip()
            if start < 0 or end < start:
                raise ValueError("Invalid transcript timestamp")
            if body:
                speaker = str(segment.get("speaker") or "").strip()
                if speaker:
                    speakers[str(ordinal)] = speaker[:200]
                prepared.append(
                    (
                        uuid4().hex,
                        identifier,
                        ordinal,
                        start,
                        end,
                        body,
                        segment.get("track") or "",
                        segment.get("language"),
                        content_hash(body),
                    )
                )
        if speakers:
            stored_settings["speakers"] = speakers
        with self.write() as connection:
            if not row(
                connection, "SELECT id FROM meetings WHERE id=? AND deleted_at IS NULL", (meeting_id,)
            ):
                raise KeyError(meeting_id)
            existing = row(connection, "SELECT meeting_id,kind FROM revisions WHERE id=?", (identifier,))
            if existing:
                if (existing["meeting_id"], existing["kind"]) != (meeting_id, kind):
                    raise ValueError("Transcript identifier is already in use")
                return identifier
            if parent_id and not row(
                connection,
                "SELECT id FROM revisions WHERE id=? AND meeting_id=?",
                (parent_id, meeting_id),
            ):
                raise ValueError("Invalid parent transcript")
            connection.execute(
                "INSERT INTO revisions VALUES (?,?,?,?,?,?,?)",
                (identifier, meeting_id, parent_id, kind, model, dumps(stored_settings), now()),
            )
            connection.executemany("INSERT INTO segments VALUES (?,?,?,?,?,?,?,?,?)", prepared)
        return identifier

    def transcripts(self, meeting_id: str) -> list[dict]:
        with self.connect() as connection:
            return [
                _settings(record, "settings")
                for record in rows(
                    connection.execute(
                        """SELECT r.* FROM revisions r JOIN meetings m ON m.id=r.meeting_id
                       WHERE m.deleted_at IS NULL AND m.id=? ORDER BY r.created_at DESC,r.id""",
                        (meeting_id,),
                    )
                )
            ]

    def segments(self, revision_id: str) -> list[dict]:
        with self.connect() as connection:
            segments = rows(
                connection.execute(
                    """SELECT s.* FROM segments s JOIN revisions r ON r.id=s.revision_id
                   JOIN meetings m ON m.id=r.meeting_id
                   WHERE s.revision_id=? AND m.deleted_at IS NULL
                   ORDER BY start_ms,ordinal""",
                    (revision_id,),
                )
            )
            revision = row(connection, "SELECT settings FROM revisions WHERE id=?", (revision_id,))
        speakers = json.loads(revision["settings"]).get("speakers", {}) if revision else {}
        return [segment | {"speaker": speakers.get(str(segment["ordinal"]), "")} for segment in segments]

    def save_prompt(
        self,
        name: str,
        instructions: str,
        *,
        headings=None,
        language: str = "en",
        example: str = "",
        prompt_id: str | None = None,
    ) -> str:
        name = name.strip()
        instructions = instructions.strip()
        if not name or not instructions:
            raise ValueError("Prompt name and instructions are required")
        revision_id = uuid4().hex
        with self.write() as connection:
            parent = self._prompt(connection, prompt_id) if prompt_id else None
            if prompt_id and (not parent or parent["deleted"]):
                raise KeyError(prompt_id)
            identifier = prompt_id or revision_id
            connection.execute(
                """INSERT INTO prompt_revisions
                   (id,prompt_id,parent_id,name,instructions,headings,language,example,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    revision_id,
                    identifier,
                    parent["id"] if parent else None,
                    name,
                    instructions,
                    dumps(headings or []),
                    language,
                    example,
                    now(),
                ),
            )
        return identifier

    @staticmethod
    def _prompt(connection, prompt_id: str) -> dict | None:
        return row(
            connection,
            """SELECT * FROM prompt_revisions WHERE prompt_id=?
                    ORDER BY created_at DESC,id DESC LIMIT 1""",
            (prompt_id,),
        )

    def prompts(self) -> list[dict]:
        with self.connect() as connection:
            return [
                _settings(record, "headings")
                for record in rows(
                    connection.execute("""
                    WITH ranked AS (
                        SELECT *, row_number() OVER (
                            PARTITION BY prompt_id ORDER BY created_at DESC, id DESC
                        ) AS priority FROM prompt_revisions
                    )
                    SELECT prompt_id AS id, id AS revision_id, name,instructions,headings,language,example
                    FROM ranked WHERE priority=1 AND deleted=0 ORDER BY name COLLATE NOCASE,prompt_id
                """)
                )
            ]

    def get_prompt(self, prompt_id: str) -> dict:
        with self.connect() as connection:
            record = self._prompt(connection, prompt_id)
        if not record or record["deleted"]:
            raise KeyError(prompt_id)
        record["revision_id"] = record["id"]
        record["id"] = record["prompt_id"]
        return _settings(record, "headings")

    def delete_prompt(self, prompt_id: str) -> None:
        with self.write() as connection:
            parent = self._prompt(connection, prompt_id)
            if parent is None:
                raise KeyError(prompt_id)
            if not parent["deleted"]:
                connection.execute(
                    "INSERT INTO prompt_revisions VALUES (?,?,?,?,?,?,?,?,?,1)",
                    (
                        uuid4().hex,
                        prompt_id,
                        parent["id"],
                        parent["name"],
                        "",
                        "[]",
                        parent["language"],
                        "",
                        now(),
                    ),
                )

    def save_result(
        self,
        meeting_id: str,
        revision_id: str,
        prompt,
        model: str,
        output,
        *,
        question: str | None = None,
        result_id: str | None = None,
    ) -> str:
        identifier = result_id or uuid4().hex
        if not valid_id(identifier):
            raise ValueError("Invalid result identifier")
        with self.write() as connection:
            if not row(
                connection,
                "SELECT id FROM revisions WHERE id=? AND meeting_id=?",
                (revision_id, meeting_id),
            ):
                raise ValueError("Invalid source transcript")
            existing = row(
                connection, "SELECT meeting_id,revision_id,question FROM results WHERE id=?", (identifier,)
            )
            if existing:
                if (existing["meeting_id"], existing["revision_id"], existing["question"]) != (
                    meeting_id,
                    revision_id,
                    question,
                ):
                    raise ValueError("Result identifier is already in use")
                return identifier
            connection.execute(
                "INSERT INTO results VALUES (?,?,?,?,?,?,?,?)",
                (identifier, meeting_id, revision_id, dumps(prompt), model, dumps(output), question, now()),
            )
        return identifier

    def results(self, meeting_id: str) -> list[dict]:
        with self.connect() as connection:
            return [
                _settings(record, "prompt", "output")
                for record in rows(
                    connection.execute(
                        "SELECT * FROM results WHERE meeting_id=? ORDER BY created_at DESC,id",
                        (meeting_id,),
                    )
                )
            ]
