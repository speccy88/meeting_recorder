"""Verified, user-initiated exchange of complete meeting libraries."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import struct
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

import apsw

from .library import PORTABLE_TABLES, SCHEMA_VERSION, Library, content_hash, dumps, row, rows, valid_id
from .search import EmbeddingSpace

FORMAT = "meeting-recorder-library"
ARCHIVE_VERSION = 1
BLOCK_SIZE = 1024 * 1024
MANIFEST_LIMIT = 64 * BLOCK_SIZE
PORTABLE_COLUMNS = {
    "meetings": "id title created_at updated_at audio_deleted_at deleted_at",
    "revisions": "id meeting_id parent_id kind model settings created_at",
    "segments": "id revision_id ordinal start_ms end_ms text track language content_hash",
    "prompt_revisions": "id prompt_id parent_id name instructions headings language example created_at deleted",
    "results": "id meeting_id revision_id prompt model output question created_at",
    "embedding_spaces": "id provider model revision dimensions",
    "embeddings": "space_id segment_id content_hash vector",
}
KEY_COLUMNS = {"embeddings": ("space_id", "segment_id")}


def _zip(path, mode, password):
    if password is None:
        return ZipFile(path, mode, compression=ZIP_STORED, allowZip64=True)
    import pyzipper

    archive = pyzipper.AESZipFile(
        path,
        mode,
        compression=ZIP_STORED,
        allowZip64=True,
        encryption=pyzipper.WZ_AES,
    )
    archive.setpassword(password.encode("utf-8"))
    return archive


def _copy_checked(source, destination, *, limit=None) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while block := source.read(BLOCK_SIZE):
        size += len(block)
        if limit is not None and size > limit:
            raise ValueError("Archive member exceeds its declared size")
        digest.update(block)
        if destination:
            destination.write(block)
    return size, digest.hexdigest()


def _stat_file(path: Path) -> tuple[int, str]:
    with path.open("rb") as source:
        return _copy_checked(source, None)


def _write_member(archive, name: str, source: Path, expected=None):
    with source.open("rb") as data, archive.open(name, "w", force_zip64=True) as destination:
        actual = _copy_checked(data, destination)
    if expected and expected != actual:
        raise ValueError("Recording content changed during export. Retry the export.")
    return {"size": actual[0], "sha256": actual[1]}


def _media_paths(library: Library, meetings: list[tuple[str, str | None]]):
    for meeting_id, audio_deleted in meetings:
        if not audio_deleted:
            yield from _asset_paths(library.media_dir(meeting_id), meeting_id, "audio")
        yield from _asset_paths(library.slides_dir(meeting_id), meeting_id, "slides")


def _asset_paths(root: Path, meeting_id: str, kind: str):
    if not root.is_dir() or root.is_symlink():
        return
    manifest_path = root / "capture.json"
    if kind == "audio" and manifest_path.is_file() and not manifest_path.is_symlink():
        capture = json.loads(manifest_path.read_text(encoding="utf-8"))
        if capture.get("state") in {"recording", "paused"}:
            raise ValueError("Stop or recover active recordings before exporting a complete library")
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.name.endswith((".tmp", ".part")):
            continue
        relative = path.relative_to(root)
        if any(part.startswith(".incoming-") for part in relative.parts):
            continue
        yield meeting_id, kind, relative.as_posix(), path


def export_library(library: Library, path: str | Path, password: str | None = None) -> dict:
    """Write an atomic ZIP64 archive with a consistent SQLite snapshot and retained media."""
    output = Path(path).expanduser().resolve()
    if output == library.db_path or any(
        output.is_relative_to(directory) for directory in (library.recordings_dir, library.slides_root)
    ):
        raise ValueError("Choose an export path outside the active library files")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=output.parent) as temporary:
        workspace = Path(temporary)
        snapshot_path = workspace / "library.sqlite3"
        snapshot = apsw.Connection(str(snapshot_path))
        try:
            with library.connect() as source, snapshot.backup("main", source, "main") as backup:
                while not backup.done:
                    backup.step(256)
            snapshot.pragma("journal_mode", "DELETE")
            live_meetings = list(
                snapshot.execute("""
                SELECT id,audio_deleted_at FROM meetings WHERE deleted_at IS NULL
                ORDER BY id
            """)
            )
            snapshot.execute("""
                DROP TRIGGER segment_insert;
                DROP TRIGGER segment_delete;
                DROP TABLE transcript_fts;
                VACUUM;
            """)
        finally:
            snapshot.close()
        manifest = {
            "format": FORMAT,
            "version": ARCHIVE_VERSION,
            "bundle_id": uuid4().hex,
            "database": None,
            "media": [],
        }
        pending = workspace / "archive.tmp"
        with _zip(pending, "w", password) as archive:
            manifest["database"] = _write_member(archive, "library.sqlite3", snapshot_path)
            stored = set()
            for meeting_id, kind, relative, source_file in _media_paths(library, live_meetings):
                metadata = _stat_file(source_file)
                size, digest = metadata
                if digest not in stored:
                    _write_member(archive, f"media/{digest}", source_file, metadata)
                    stored.add(digest)
                manifest["media"].append(
                    {
                        "meeting_id": meeting_id,
                        "kind": kind,
                        "path": relative,
                        "size": size,
                        "sha256": digest,
                    }
                )
            if len(encoded := dumps(manifest).encode("utf-8")) > MANIFEST_LIMIT:
                raise ValueError("The archive manifest is too large")
            archive.writestr("manifest.json", encoded)
        with pending.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(pending, output)
    return {"path": str(output), "media": len(manifest["media"])}


def _safe_relative(value: str) -> str:
    if not isinstance(value, str) or "\\" in value or ":" in value or len(value) > 512:
        raise ValueError("Invalid media path in archive")
    path = PurePosixPath(value)
    reserved = {"con", "prn", "aux", "nul"} | {
        f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)
    }
    if (
        not path.parts
        or path.is_absolute()
        or any(
            part in {".", ".."}
            or part[-1] in " ."
            or part.split(".")[0].casefold() in reserved
            or any(ord(character) < 32 or character in '<>"|?*' for character in part)
            for part in path.parts
        )
    ):
        raise ValueError("Invalid media path in archive")
    return path.as_posix()


def _validate_metadata(item):
    if not isinstance(item, dict) or type(item.get("size")) is not int or item["size"] < 0:
        raise ValueError("Invalid archive size")
    if not isinstance(item.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"]):
        raise ValueError("Invalid archive checksum")
    return item["size"], item["sha256"]


def _extract_member(archive, entry: str, target: Path, metadata: dict):
    expected = _validate_metadata(metadata)
    if archive.getinfo(entry).file_size != expected[0]:
        raise ValueError("Archive member length does not match manifest")
    with archive.open(entry) as source, target.open("xb") as destination:
        if _copy_checked(source, destination, limit=expected[0]) != expected:
            raise ValueError("Archive member checksum mismatch")
        destination.flush()
        os.fsync(destination.fileno())


@contextmanager
def _read_bundle(library: Library, path: str | Path, password: str | None, *, media: bool):
    with tempfile.TemporaryDirectory(prefix=".merge-", dir=library.data_dir) as temporary:
        workspace = Path(temporary)
        with _zip(path, "r", password) as archive:
            members = archive.namelist()
            allowed = set(members)
            if len(allowed) != len(members):
                raise ValueError("Archive contains duplicate entries")
            if archive.getinfo("manifest.json").file_size > MANIFEST_LIMIT:
                raise ValueError("The archive manifest is too large")
            with archive.open("manifest.json") as manifest_file:
                manifest = json.loads(manifest_file.read(MANIFEST_LIMIT + 1))
            if (
                not isinstance(manifest, dict)
                or manifest.get("format") != FORMAT
                or manifest.get("version") != ARCHIVE_VERSION
                or not valid_id(manifest.get("bundle_id"))
                or not isinstance(manifest.get("media"), list)
            ):
                raise ValueError("Unsupported library archive")
            database = workspace / "library.sqlite3"
            _extract_member(archive, "library.sqlite3", database, manifest["database"])
            blobs = {}
            destinations = set()
            for entry in manifest["media"]:
                size, digest = _validate_metadata(entry)
                meeting_id = entry.get("meeting_id")
                kind = entry.get("kind", "audio")
                relative = _safe_relative(entry.get("path"))
                destination_key = meeting_id, kind, relative.casefold()
                if (
                    not valid_id(meeting_id)
                    or kind not in {"audio", "slides"}
                    or destination_key in destinations
                ):
                    raise ValueError("Invalid or duplicate archive media destination")
                destinations.add(destination_key)
                entry["path"] = relative
                entry["kind"] = kind
                if digest in blobs and size != blobs[digest]:
                    raise ValueError("Archive declares two lengths for the same checksum")
                blobs[digest] = size
            entries = {"manifest.json", "library.sqlite3"} | {f"media/{digest}" for digest in blobs}
            if entries != allowed:
                raise ValueError("Library archive has missing or unexpected entries")
            if media:
                for digest, size in blobs.items():
                    _extract_member(
                        archive,
                        f"media/{digest}",
                        workspace / digest,
                        {
                            "size": size,
                            "sha256": digest,
                        },
                    )
        source = apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY)
        try:
            source.pragma("trusted_schema", False)
            source.config(apsw.SQLITE_DBCONFIG_DEFENSIVE, True)
            if source.pragma("user_version") != SCHEMA_VERSION:
                raise ValueError("The library archive requires a compatible app version")
            table_types = {record[1]: record[2] for record in source.execute("PRAGMA table_list")}
            if any(table_types.get(table) != "table" for table in PORTABLE_TABLES):
                raise ValueError("Archive is missing required ordinary SQLite tables")
            normalized = {}
            for table in PORTABLE_TABLES:
                columns = ", ".join(PORTABLE_COLUMNS[table].split())
                normalized[table] = rows(source.execute(f"SELECT {columns} FROM {table}"))
            _validate_records(normalized)
            meeting_ids = {item["id"] for item in normalized["meetings"] if not item["deleted_at"]}
            audio_ids = {
                item["id"]
                for item in normalized["meetings"]
                if not item["deleted_at"] and not item["audio_deleted_at"]
            }
            if any(
                entry["meeting_id"] not in (audio_ids if entry["kind"] == "audio" else meeting_ids)
                for entry in manifest["media"]
            ):
                raise ValueError("Archive media has no matching live meeting")
            yield normalized, manifest, workspace
        finally:
            source.close()


def _validate_records(records):
    for table in ("meetings", "revisions", "segments", "prompt_revisions", "results"):
        for item in records[table]:
            for column in ("id", "meeting_id", "revision_id", "parent_id", "prompt_id"):
                if column in item and item[column] is not None and not valid_id(item[column]):
                    raise ValueError("Archive contains an invalid object identifier")
    for item in records["segments"]:
        if content_hash(item["text"]) != item["content_hash"]:
            raise ValueError("Archive contains a mismatched transcript digest")
    segment_hashes = {item["id"]: item["content_hash"] for item in records["segments"]}
    spaces = {}
    for item in records["embedding_spaces"]:
        space = EmbeddingSpace(item["provider"], item["model"], item["revision"], item["dimensions"])
        if space.id != item["id"]:
            raise ValueError("Archive contains an invalid embedding space")
        spaces[space.id] = space.dimensions
    for item in records["embeddings"]:
        dimensions = spaces.get(item["space_id"])
        if (
            not dimensions
            or not isinstance(item["vector"], bytes)
            or len(item["vector"]) != 4 * dimensions
            or segment_hashes.get(item["segment_id"]) != item["content_hash"]
        ):
            raise ValueError("Archive contains an invalid embedding")
        vector = struct.unpack(f"<{dimensions}f", item["vector"])
        if not all(math.isfinite(value) for value in vector) or not any(vector):
            raise ValueError("Archive contains a nonfinite or zero embedding")


def _preview(connection, incoming, manifest):
    local = {item["id"]: item for item in rows(connection.execute("SELECT * FROM meetings"))}
    additions = deletions = audio_deletions = 0
    affected = set()
    for incoming_item in incoming["meetings"]:
        saved = local.get(incoming_item["id"])
        if saved is None:
            additions += not incoming_item["deleted_at"]
        else:
            if incoming_item["updated_at"] > saved["updated_at"]:
                affected.add(incoming_item["id"])
            audio_deletions += bool(incoming_item["audio_deleted_at"] and not saved["audio_deleted_at"])
            deletions += bool(incoming_item["deleted_at"] and not saved["deleted_at"])
    conflicts = []
    new_revisions = {}
    for table, label, identity in (
        ("revisions", "transcript", "meeting_id"),
        ("prompt_revisions", "prompt", "prompt_id"),
    ):
        known_ids = {identifier for (identifier,) in connection.execute(f"SELECT id FROM {table}")}
        new_revisions[label] = 0
        parents = {}
        for existing in rows(
            connection.execute(f"SELECT id,parent_id FROM {table} WHERE parent_id IS NOT NULL")
        ):
            parents.setdefault(existing["parent_id"], set()).add(existing["id"])
        for candidate in incoming[table]:
            if candidate["id"] not in known_ids:
                new_revisions[label] += 1
                if label == "transcript" and candidate[identity] in local:
                    affected.add(candidate[identity])
                if parents.get(candidate["parent_id"]):
                    conflicts.append(
                        {"kind": label, "id": candidate[identity], "revision_id": candidate["id"]}
                    )
    return {
        "additions": additions,
        "updates": len(affected),
        "deletions": deletions,
        "audio_deletions": audio_deletions,
        "new_transcripts": new_revisions["transcript"],
        "new_prompt_revisions": new_revisions["prompt"],
        "conflicts": conflicts,
        "media": len(manifest["media"]),
    }


def preview_merge(library: Library, path: str | Path, password: str | None = None) -> dict:
    with (
        _read_bundle(library, path, password, media=False) as (incoming, manifest, _),
        library.connect() as connection,
    ):
        return _preview(connection, incoming, manifest)


def _insert_record(connection, table, record):
    columns = PORTABLE_COLUMNS[table].split()
    identity = KEY_COLUMNS.get(table, ("id",))
    existing = row(
        connection,
        f"SELECT {', '.join(columns)} FROM {table} WHERE "
        + " AND ".join(f"{column}=?" for column in identity),
        tuple(record[column] for column in identity),
    )
    if existing:
        if existing != record and table != "embeddings":
            raise ValueError(f"Archive reuses a {table} identifier with different content")
        return
    connection.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
        tuple(record[column] for column in columns),
    )


def _publish_media(library, manifest, workspace, active, audio_allowed, added, conflicts):
    for entry in manifest["media"]:
        meeting_id = entry["meeting_id"]
        is_audio = entry["kind"] == "audio"
        if meeting_id not in (audio_allowed if is_audio else active):
            continue
        media_root = library.media_dir(meeting_id) if is_audio else library.slides_dir(meeting_id)
        destination = media_root / entry["path"]
        if not destination.resolve().is_relative_to(media_root.resolve()) or media_root.is_symlink():
            raise ValueError("Unexpected link in local media storage")
        if destination.exists() and _stat_file(destination)[1] != entry["sha256"]:
            conflicts.append({"kind": "media", "id": meeting_id, "path": entry["path"]})
            destination = media_root / ".merge-conflicts" / manifest["bundle_id"] / entry["path"]
        if not destination.resolve().is_relative_to(media_root.resolve()) or media_root.is_symlink():
            raise ValueError("Unexpected link in local media storage")
        if destination.exists():
            if _stat_file(destination)[1] != entry["sha256"]:
                raise ValueError("Conflicting content at the same media destination")
            continue
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        original = workspace / entry["sha256"]
        try:
            os.link(original, destination)
        except OSError:
            temporary = destination.with_name(".incoming-" + uuid4().hex)
            try:
                with original.open("rb") as source, temporary.open("xb") as target:
                    shutil.copyfileobj(source, target, BLOCK_SIZE)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
            added.append(destination)
        else:
            added.append(destination)


def _merge(library, path, password, *, restore):
    added = []
    with _read_bundle(library, path, password, media=True) as (incoming, manifest, workspace):
        try:
            with library.write() as connection:
                if restore and connection.execute("SELECT EXISTS(SELECT 1 FROM meetings)").get:
                    raise ValueError("Restore requires a new library. Use Merge Library to combine records.")
                report = _preview(connection, incoming, manifest)
                report["path"] = str(path)
                for meeting in incoming["meetings"]:
                    connection.execute(
                        """
                        INSERT INTO meetings (id,title,created_at,updated_at,audio_deleted_at,deleted_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET
                          title=CASE WHEN (excluded.updated_at,excluded.title)>(meetings.updated_at,meetings.title)
                                     THEN excluded.title ELSE meetings.title END,
                          updated_at=max(meetings.updated_at,excluded.updated_at),
                          audio_deleted_at=coalesce(meetings.audio_deleted_at,excluded.audio_deleted_at),
                          deleted_at=coalesce(meetings.deleted_at,excluded.deleted_at)
                    """,
                        tuple(meeting[column] for column in PORTABLE_COLUMNS["meetings"].split()),
                    )
                active = {
                    identifier
                    for (identifier,) in connection.execute(
                        "SELECT id FROM meetings WHERE deleted_at IS NULL"
                    )
                }
                connection.execute(
                    "DELETE FROM revisions WHERE meeting_id IN (SELECT id FROM meetings WHERE deleted_at IS NOT NULL)"
                )
                revisions = {item["id"] for item in incoming["revisions"] if item["meeting_id"] in active}
                segments = {item["id"] for item in incoming["segments"] if item["revision_id"] in revisions}
                for table in PORTABLE_TABLES[1:]:
                    for record in incoming[table]:
                        if table == "revisions" and record["id"] not in revisions:
                            continue
                        if table == "segments" and record["id"] not in segments:
                            continue
                        if table == "results" and record["revision_id"] not in revisions:
                            continue
                        if table == "embeddings" and record["segment_id"] not in segments:
                            continue
                        _insert_record(connection, table, record)
                audio_allowed = {
                    identifier
                    for (identifier,) in connection.execute("""
                    SELECT id FROM meetings WHERE deleted_at IS NULL AND audio_deleted_at IS NULL
                """)
                }
                _publish_media(
                    library, manifest, workspace, active, audio_allowed, added, report["conflicts"]
                )
        except BaseException:
            for destination in added:
                destination.unlink(missing_ok=True)
            raise
    library.purge_deleted_audio()
    return report


def merge_library(library: Library, path: str | Path, password: str | None = None) -> dict:
    return _merge(library, path, password, restore=False)


def restore_library(library: Library, path: str | Path, password: str | None = None) -> dict:
    return _merge(library, path, password, restore=True)
