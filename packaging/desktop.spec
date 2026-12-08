"""Build the desktop bundle from the same Python entry point used by the CLI."""

import importlib.util
import os
from pathlib import Path
import platform
import sys

from PIL import Image, ImageDraw

root = Path(SPECPATH).parent
packaging = root / "build" / "packaging"
packaging.mkdir(parents=True, exist_ok=True)
icon = Image.new("RGBA", (512, 512))
draw = ImageDraw.Draw(icon)
draw.rounded_rectangle((15, 15, 497, 497), 109, fill="#142935")
for x, height in zip((130, 205, 280, 355), (110, 235, 178, 95)):
    top = (512 - height) // 2
    draw.rounded_rectangle((x, top, x + 35, top + height), 17, fill="#77dfc1")
icon.save(packaging / "meeting-recorder.png")
icon_file = packaging / ("meeting-recorder.icns" if sys.platform == "darwin" else "meeting-recorder.ico")
icon.save(icon_file)

binaries = []
vector_package = importlib.util.find_spec("sqlite_vec")
if vector_package:
    vector_suffix = {"darwin": ".dylib", "win32": ".dll"}.get(sys.platform, ".so")
    extension = Path(vector_package.origin).parent / ("vec0" + vector_suffix)
    if not extension.is_file():
        raise SystemExit(f"Cannot package the SQLite vector extension: {extension}")
    binaries.append((str(extension), "meeting_recorder/native"))
if sys.platform in {"darwin", "win32"}:
    helper_name = "meeting-audio.exe" if sys.platform == "win32" else "meeting-audio"
    helper = root / "build" / "native" / helper_name
    if sys.platform == "win32":
        helper = helper.parent / "Release" / helper_name
    if not helper.is_file():
        raise SystemExit(f"Build the native capture helper first: {helper}")
    binaries.append((str(helper), "meeting_recorder/bin"))
if sys.platform == "win32" and platform.machine().lower() in {"arm64", "aarch64"}:
    extension = root / "meeting_recorder" / "native" / "vec0.dll"
    if not extension.is_file():
        raise SystemExit("Build the pinned SQLite vector extension for Windows ARM64 first.")
    binaries.append((str(extension), "meeting_recorder/native"))

a = Analysis(
    [str(root / "scripts" / "desktop_entry.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=[
        (str(root / "meeting_recorder" / "qml"), "meeting_recorder/qml"),
        (str(root / "docs" / "THIRD_PARTY.md"), "licenses"),
        (str(root / "meeting_recorder" / "speech_worker.py"), "meeting_recorder"),
    ],
    hiddenimports=["PySide6.QtQuick", "PySide6.QtQuickControls2", "PySide6.QtWidgets", "PySide6.QtDBus"]
    if sys.platform == "linux" else ["PySide6.QtQuick", "PySide6.QtQuickControls2", "PySide6.QtWidgets"],
    excludes=["PySide6.QtWebEngineCore", "PySide6.QtWebEngineQuick", "PySide6.QtWebEngineWidgets", "tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="meeting-recorder",
    console=sys.platform != "win32",
    debug=False,
    strip=False,
    upx=False,
    icon=str(icon_file) if sys.platform == "win32" else None,
    codesign_identity=os.environ.get("MEETING_RECORDER_CODESIGN_IDENTITY"),
)
distribution = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="meeting-recorder")
if sys.platform == "darwin":
    app = BUNDLE(
        distribution,
        name="Meeting Recorder.app",
        icon=str(icon_file),
        bundle_identifier="com.github.speccy88.meeting-recorder",
        version="0.1.2",
        info_plist={
            "CFBundleName": "Meeting Recorder",
            # PyInstaller marks console-enabled bundles background-only by default.
            "LSBackgroundOnly": False,
            "LSMinimumSystemVersion": "14.4",
            "NSAudioCaptureUsageDescription": "Record audio from the explicitly selected meeting source.",
            "NSMicrophoneUsageDescription": "Record your microphone on a separate audio track.",
            "NSHighResolutionCapable": True,
        },
    )
