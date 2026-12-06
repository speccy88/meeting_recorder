"""Build sqlite-vec from pinned upstream C sources on native Windows ARM64."""

from __future__ import annotations

import hashlib
import io
import subprocess
import sys
import urllib.request
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

SQLITE_URL = "https://www.sqlite.org/2026/sqlite-amalgamation-3540100.zip"
SQLITE_HASH = "0a9c8e34352dad46006aa82836d5383bff9dc6bc9ce5a60553c05aa30e6ad1f9"
VECTOR_URL = "https://github.com/asg017/sqlite-vec/releases/download/v0.1.9/sqlite-vec-0.1.9-amalgamation.zip"
VECTOR_HASH = "b87cdda12112657ba5ab8842f0088a4090982eaf41f22b2bd6d495b81765a8c9"


def copy_sources(url: str, expected: str, directory: Path, names: set[str]) -> None:
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read(16 * 1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Upstream build input checksum mismatch")
    with ZipFile(io.BytesIO(data)) as archive:
        files = {PurePosixPath(name).name: name for name in archive.namelist()}
        for name in names:
            (directory / name).write_bytes(archive.read(files[name]))


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Run this build on native Windows ARM64.")
    root = Path(__file__).resolve().parents[1]
    source = root / "build" / "sqlite-vec" / "source"
    build = source.parent / "release"
    source.mkdir(parents=True, exist_ok=True)
    copy_sources(SQLITE_URL, SQLITE_HASH, source, {"sqlite3.h", "sqlite3ext.h"})
    copy_sources(VECTOR_URL, VECTOR_HASH, source, {"sqlite-vec.c", "sqlite-vec.h"})
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.21)\nproject(vector C)\n"
        "add_library(vec0 SHARED sqlite-vec.c)\nset_property(TARGET vec0 PROPERTY C_STANDARD 11)\n"
        "target_compile_definitions(vec0 PRIVATE SQLITE_VEC_OMIT_FS NOMINMAX)\n"
        "set_target_properties(vec0 PROPERTIES WINDOWS_EXPORT_ALL_SYMBOLS TRUE)\n",
        encoding="utf-8",
    )
    subprocess.run(["cmake", "-S", str(source), "-B", str(build), "-A", "ARM64"], check=True)
    subprocess.run(["cmake", "--build", str(build), "--config", "Release"], check=True)
    destination = root / "meeting_recorder" / "native" / "vec0.dll"
    destination.parent.mkdir(exist_ok=True)
    destination.write_bytes((build / "Release" / "vec0.dll").read_bytes())


if __name__ == "__main__":
    main()
