"""Opt-in installation of pinned model and native tool files."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .paths import data_directory, load_preferences
from .providers import ProviderError


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    filename: str = Field(min_length=1, max_length=120)
    revision: str = Field(min_length=1, max_length=120)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: str = ""
    bytes: int = Field(gt=0, le=128 * 1024**3)
    license: str = ""
    executable: bool = False

    @field_validator("filename")
    @classmethod
    def safe_filename(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value) or value.endswith("."):
            raise ValueError("Artifact filename must be a portable basename.")
        return value


def _check(path: Path, artifact: Artifact) -> bool:
    if not path.is_file() or path.stat().st_size != artifact.bytes:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == artifact.sha256


def _target(data_dir: Path, artifact: Artifact) -> Path:
    return Path(data_dir) / "models" / artifact.sha256 / artifact.filename


def _install(temporary: Path, destination: Path, artifact: Artifact) -> Path:
    if not _check(temporary, artifact):
        temporary.unlink(missing_ok=True)
        raise ProviderError("The artifact did not match the pinned size and SHA-256.")
    if artifact.executable and os.name != "nt":
        temporary.chmod(0o700)
    os.replace(temporary, destination)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False, mode="w", encoding="utf-8") as stream:
        manifest = Path(stream.name)
        stream.write(artifact.model_dump_json(indent=2))
    try:
        os.replace(manifest, destination.with_name("artifact.json"))
    finally:
        manifest.unlink(missing_ok=True)
    return destination


def import_artifact(data_dir: Path, artifact: Artifact, source: Path) -> Path:
    destination = _target(data_dir, artifact)
    if _check(destination, artifact):
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
        with source.open("rb") as origin:
            shutil.copyfileobj(origin, stream, 1024 * 1024)
    try:
        return _install(temporary, destination, artifact)
    finally:
        temporary.unlink(missing_ok=True)


def download_artifact(data_dir: Path, artifact: Artifact, *, approved: bool, progress=lambda *_: None,
                      transport=None) -> Path:
    if not approved:
        raise ProviderError("Approve the pinned artifact download before continuing.")
    if load_preferences(data_dir).offline:
        raise ProviderError("Disable offline mode before requesting a model download.")
    destination = _target(data_dir, artifact)
    if _check(destination, artifact):
        return destination
    address = urlsplit(artifact.source)
    if address.scheme != "https" or not address.hostname or address.username or address.password:
        raise ProviderError("Model downloads require an HTTPS source URL without credentials.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    lock = destination.with_name(".download-lock")
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ProviderError("Another download owns this artifact. Check for a stale download lock.") from None
    try:
        offset = partial.stat().st_size if partial.exists() else 0
        if offset == artifact.bytes and _check(partial, artifact):
            return _install(partial, destination, artifact)
        if offset >= artifact.bytes:
            partial.unlink(missing_ok=True)
            offset = 0
        headers = {"Range": f"bytes={offset}-", "Accept-Encoding": "identity"} if offset else {
            "Accept-Encoding": "identity"
        }
        # The content digest is verified even after redirects to a CDN or a resumed request.
        with httpx.Client(timeout=40, trust_env=False, transport=transport) as client:
            url = artifact.source
            for _attempt in range(6):
                with client.stream("GET", url, headers=headers) as reply:
                    if reply.is_redirect:
                        location = reply.headers.get("Location")
                        target = reply.url.join(location) if location else reply.url
                        if target.scheme != "https" or target.userinfo:
                            raise ProviderError("The artifact server redirected to an invalid destination.")
                        url = str(target)
                        continue
                    reply.raise_for_status()
                    mode = "wb"
                    if offset and reply.status_code == 206:
                        if not reply.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                            raise ProviderError("The server did not resume at the expected byte offset.")
                        mode = "ab"
                    else:
                        offset = 0
                    with partial.open(mode) as stream:
                        for piece in reply.iter_bytes(1024 * 1024):
                            offset += len(piece)
                            if offset > artifact.bytes:
                                raise ProviderError("The download exceeded its pinned size.")
                            stream.write(piece)
                            progress(offset, artifact.bytes)
                    return _install(partial, destination, artifact)
            raise ProviderError("Too many artifact download redirects.")
    finally:
        os.close(descriptor)
        lock.unlink(missing_ok=True)


def main() -> None:
    from .providers import error_message

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path)
    action = parser.add_subparsers(dest="action", required=True)
    listing = action.add_parser("list")
    listing.set_defaults(action="list")
    importing = action.add_parser("import")
    importing.add_argument("manifest", type=Path)
    importing.add_argument("file", type=Path)
    downloading = action.add_parser("download")
    downloading.add_argument("manifest", type=Path)
    downloading.add_argument("--approve", action="store_true")
    options = parser.parse_args()
    directory = data_directory(options.data_dir)
    try:
        if options.action == "list":
            manifests = (directory / "models").glob("*/artifact.json")
            installed = [json.loads(item.read_text(encoding="utf-8")) for item in manifests]
            print(json.dumps(installed, indent=2))
        else:
            artifact = Artifact.model_validate_json(options.manifest.read_text(encoding="utf-8"))
            if options.action == "import":
                result = import_artifact(directory, artifact, options.file)
            else:
                result = download_artifact(directory, artifact, approved=options.approve)
            print(result)
    except (OSError, ValueError, ProviderError, httpx.HTTPError) as error:
        parser.exit(1, error_message(error) + "\n")


if __name__ == "__main__":
    main()
