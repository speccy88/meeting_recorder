"""Opt-in slide snapshots and offline OCR, separate from audio capture."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtMultimedia import QMediaCaptureSession, QScreenCapture, QVideoFrame, QVideoSink, QWindowCapture

SLIDE_FILENAME = re.compile(r"slide-([0-9]{12})\.png")
THUMBNAIL_SIZE = (64, 36)


class SlideDetector:
    """Wait for a changed image to settle before saving a slide."""

    def __init__(self, change_threshold: float = 0.11, settle_threshold: float = 0.035):
        self._last = None
        self._candidate = None
        self._threshold = change_threshold
        self._settle = settle_threshold

    @staticmethod
    def _samples(image: QImage) -> bytes:
        thumbnail = image.scaled(
            *THUMBNAIL_SIZE, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        grayscale = thumbnail.convertToFormat(QImage.Format.Format_Grayscale8)
        return bytes(grayscale.constBits())

    @staticmethod
    def _distance(first: bytes, second: bytes) -> float:
        return sum(abs(a - b) for a, b in zip(first, second, strict=True)) / (255.0 * len(first))

    def changed(self, image: QImage) -> bool:
        if image.isNull():
            return False
        sample = self._samples(image)
        if self._last is None:
            self._last = sample
            return True
        if self._distance(self._last, sample) < self._threshold:
            self._candidate = None
            return False
        if self._candidate is not None and self._distance(self._candidate, sample) <= self._settle:
            self._last, self._candidate = sample, None
            return True
        self._candidate = sample
        return False


def _save_slide(directory: Path, at_ms: int, image: QImage) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"slide-{max(0, at_ms):012d}.png"
    if target.exists():
        return target
    thumbnail = image
    if image.width() > 1920 or image.height() > 1080:
        thumbnail = image.scaled(
            1920, 1080, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
    with NamedTemporaryFile(prefix=".slide-", suffix=".tmp", dir=directory, delete=False) as temp_file:
        temporary = Path(temp_file.name)
    try:
        if not thumbnail.save(str(temporary), "PNG"):
            raise OSError("The slide could not be written.")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def list_slides(directory: str | Path) -> list[dict]:
    slides = []
    for candidate in sorted(Path(directory).glob("slide-*.png")):
        matched = SLIDE_FILENAME.fullmatch(candidate.name)
        if not matched or candidate.is_symlink() or not candidate.is_file():
            continue
        text_path = candidate.with_suffix(".txt")
        text = ""
        if text_path.is_file() and not text_path.is_symlink():
            with text_path.open(encoding="utf-8") as stream:
                text = stream.read(200_000)
        slides.append(
            {
                "at_ms": int(matched.group(1)),
                "path": str(candidate),
                "url": QUrl.fromLocalFile(str(candidate)).toString(),
                "text": text,
            }
        )
    return slides


def ocr_slide(path: str | Path, language: str = "eng+fra") -> str:
    image = Path(path).resolve()
    if not image.is_file() or not SLIDE_FILENAME.fullmatch(image.name):
        raise ValueError("Choose a retained slide image.")
    if not re.fullmatch(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*", language):
        raise ValueError("Choose a valid Tesseract language code.")
    tesseract = shutil.which("tesseract")
    if tesseract is None:
        raise RuntimeError("Install Tesseract and its language data to read text from slides.")
    try:
        result = subprocess.run(
            [tesseract, str(image), "stdout", "-l", language],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Slide text recognition timed out.") from None
    except subprocess.CalledProcessError:
        raise RuntimeError("Slide recognition failed. Check the selected Tesseract language data.") from None
    text = result.stdout[:800_000].decode("utf-8", errors="replace").strip()
    with NamedTemporaryFile(
        mode="w", prefix=".ocr-", suffix=".tmp", encoding="utf-8", dir=image.parent, delete=False
    ) as out:
        temporary = Path(out.name)
        out.write(text)
    try:
        temporary.replace(image.with_suffix(".txt"))
    finally:
        temporary.unlink(missing_ok=True)
    return text


class SlideCapture(QObject):
    slide_saved = Signal(int, str)
    error = Signal(str)
    active_changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.screen = QScreenCapture(self)
        self.window = QWindowCapture(self)
        self.session = QMediaCaptureSession(self)
        self.sink = QVideoSink(self)
        self.session.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self._frame)
        self.timer = QTimer(self)
        self.timer.setInterval(650)
        self.timer.timeout.connect(self._sample_frame)
        for capture in (self.screen, self.window):
            capture.errorOccurred.connect(self._backend_error)
            capture.activeChanged.connect(self._state_changed)
        self._screens = []
        self._windows = []
        self._directory = None
        self._timeline = None
        self._detector = SlideDetector()
        self._latest_frame = None

    def sources(self) -> list[dict]:
        if QGuiApplication.platformName().startswith("wayland"):
            return [{"kind": "portal", "index": 0, "label": "Choose a screen in the system picker"}]
        self._screens = QGuiApplication.screens()
        self._windows = [window for window in QWindowCapture.capturableWindows() if window.isValid()]
        result = [
            {"kind": "screen", "index": index, "label": screen.name() or f"Display {index + 1}"}
            for index, screen in enumerate(self._screens)
        ]
        result.extend(
            {"kind": "window", "index": index, "label": window.description() or f"Window {index + 1}"}
            for index, window in enumerate(self._windows)
        )
        return result

    def start(
        self, kind: str, index: int, directory: str | Path, timeline, *, confirmed: bool = False
    ) -> None:
        if not confirmed:
            raise PermissionError("Confirm the selected screen or window before capturing slides.")
        if not callable(timeline):
            raise TypeError("Slide capture requires the recording timeline.")
        self.stop()
        self._directory = Path(directory)
        self._timeline = timeline
        self._detector = SlideDetector()
        if kind == "window" and 0 <= index < len(self._windows) and self._windows[index].isValid():
            self.window.setWindow(self._windows[index])
            self.session.setWindowCapture(self.window)
            self.window.start()
        elif kind == "screen" and 0 <= index < len(self._screens):
            if self._screens[index] not in QGuiApplication.screens():
                raise ValueError("The selected display was disconnected.")
            self.screen.setScreen(self._screens[index])
            self.screen.setMaximumFrameRate(2.0)
            self.session.setScreenCapture(self.screen)
            self.screen.start()
        elif kind == "portal" and QGuiApplication.platformName().startswith("wayland"):
            self.screen.setScreen(None)
            self.screen.setMaximumFrameRate(2.0)
            self.session.setScreenCapture(self.screen)
            self.screen.start()
        else:
            raise ValueError("Choose an available screen or window for slide capture.")
        if self._timeline is not None:
            self.timer.start()

    def stop(self) -> None:
        self._timeline = None
        self._latest_frame = None
        self.timer.stop()
        self.screen.stop()
        self.window.stop()
        self.session.setScreenCapture(None)
        self.session.setWindowCapture(None)

    def is_active(self) -> bool:
        return self.screen.isActive() or self.window.isActive()

    def _state_changed(self, _active) -> None:
        self.active_changed.emit(self.is_active())

    def _backend_error(self, _code, message) -> None:
        self.stop()
        self.error.emit(message or "Slide capture is unavailable for this source.")

    def _frame(self, frame) -> None:
        if self._timeline is not None and frame.isValid():
            at_ms = self._timeline()
            if at_ms is not None:
                self._latest_frame = QVideoFrame(frame), int(at_ms)

    def _sample_frame(self) -> None:
        if self._timeline is None or self._latest_frame is None:
            return
        if self._timeline() is None:
            return
        frame, at_ms = self._latest_frame
        image = frame.toImage()
        if self._detector.changed(image):
            try:
                path = _save_slide(self._directory, at_ms, image)
            except OSError:
                self.stop()
                self.error.emit("The slide could not be saved.")
                return
            self.slide_saved.emit(at_ms, str(path))
