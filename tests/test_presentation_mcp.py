import pytest
from PySide6.QtGui import QColor, QImage

from meeting_recorder.library import Library
from meeting_recorder.mcp_server import ScopedLibrary
from meeting_recorder.presentation import SlideDetector, _save_slide, list_slides


def _image(color):
    image = QImage(320, 180, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    return image


def test_slide_detector_deduplicates_and_waits_for_transition(tmp_path):
    detector = SlideDetector()
    black = _image("black")
    white = _image("white")
    assert detector.changed(black)
    assert not detector.changed(black)
    assert not detector.changed(white)
    assert detector.changed(white)
    assert not detector.changed(white)

    original = _save_slide(tmp_path, 1200, black)
    assert _save_slide(tmp_path, 1200, white) == original
    original.with_suffix(".txt").write_text("Equipment EQ-170", encoding="utf-8")
    slides = list_slides(tmp_path)
    assert len(slides) == 1
    assert slides[0]["at_ms"] == 1200
    assert slides[0]["text"] == "Equipment EQ-170"
    assert QImage(str(original)).pixelColor(0, 0) == QColor("black")


def test_mcp_scope_contains_only_selected_meetings_and_revisions(tmp_path):
    library = Library(tmp_path)
    public = library.create_meeting("Authorized")
    private = library.create_meeting("Private")
    allowed_revision = library.add_transcript(
        public,
        [{"start_ms": 200, "end_ms": 900, "text": "Energy readings."}],
        model="fixture",
    )
    private_revision = library.add_transcript(
        private,
        [{"start_ms": 300, "end_ms": 600, "text": "Private energy."}],
        model="fixture",
    )
    scope = ScopedLibrary(library, [public])
    assert [item["id"] for item in scope.meetings()] == [public]
    assert [item["revision_id"] for item in scope.search("energy")] == [allowed_revision]
    assert scope.transcript(public)["segments"][0]["start_ms"] == 200
    with pytest.raises(PermissionError):
        scope.transcript(private)
    with pytest.raises(ValueError):
        scope.transcript(public, private_revision)
