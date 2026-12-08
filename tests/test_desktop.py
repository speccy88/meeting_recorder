from __future__ import annotations

import os
import subprocess
import sys


def _check_qml(tmp_path, body):
    script = """
import sys
from pathlib import Path
from PySide6.QtCore import QObject, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication
from meeting_recorder.desktop import Desktop

QQuickStyle.setStyle("Fusion")
app = QApplication([])
controller = Desktop(Path(sys.argv[1]), run_worker=False)
engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("recorderApp", controller)
engine.load(QUrl.fromLocalFile(str(Path("meeting_recorder/qml/Main.qml").resolve())))
window = engine.rootObjects()[0]
""" + body + """
controller.shutdown()
import shiboken6
shiboken6.delete(engine)
"""
    environment = os.environ.copy()
    environment["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_qml_keeps_selected_recording_device_and_supports_either_input(tmp_path):
    _check_qml(tmp_path, """
controller._set(devices={
    "microphones":[{"id":"usb-example","name":"USB desk microphone"}],
    "system":[{"id":"teams-example","name":"Teams process"}],
})
window.setProperty("page", "recording")
app.processEvents()
window.findChild(QObject, "recordingConsent").setProperty("checked", True)
begin = window.findChild(QObject, "beginRecording")
mic = window.findChild(QObject, "microphoneSource")
system = window.findChild(QObject, "systemSource")

window.setProperty("microphoneDevice", "usb-example")
window.setProperty("systemSource", "teams-example")
app.processEvents()
assert mic.property("currentValue") == "usb-example"
assert system.property("currentValue") == "teams-example"
assert begin.property("enabled")

window.setProperty("systemEnabled", False)
assert begin.property("enabled")
controller._set(devices={"microphones": [], "system": [{"id":"teams-example","name":"Teams process"}]})
app.processEvents()
assert mic.property("currentValue") == "usb-example"
assert not begin.property("enabled")

window.setProperty("microphoneEnabled", False)
assert not begin.property("enabled")
window.setProperty("systemEnabled", True)
assert begin.property("enabled")
""")


def test_qml_types_and_saves_new_meeting_title(tmp_path):
    _check_qml(tmp_path, """
from unittest.mock import Mock, patch
from PySide6.QtCore import QEvent, QMetaObject, Qt
from PySide6.QtGui import QKeyEvent
from meeting_recorder import desktop

def type_text(text):
    for letter in text:
        app.sendEvent(window, QKeyEvent(
            QEvent.Type.KeyPress, ord(letter.upper()), Qt.KeyboardModifier.NoModifier, letter,
        ))

window.setProperty("page", "recording")
app.processEvents()
field = window.findChild(QObject, "meetingTitle")
assert field.property("activeFocus")
type_text("Energy ")
controller._set(devices={"microphones": [{"id": "test", "name": "Test mic"}], "system": []})
app.processEvents()
type_text("committee")
assert field.property("text") == "Energy committee"

with patch.object(desktop.recording, "Recorder", return_value=Mock()):
    window.findChild(QObject, "recordingConsent").setProperty("checked", True)
    assert QMetaObject.invokeMethod(window.findChild(QObject, "beginRecording"), "clicked")
    assert controller.library.meetings()[0]["title"] == "Energy committee"
""")


def test_qml_pastes_masked_key_and_keeps_entry_if_keyring_save_fails(tmp_path):
    _check_qml(tmp_path, """
from PySide6.QtCore import QMetaObject, Qt
from PySide6.QtTest import QTest
from meeting_recorder import desktop
from meeting_recorder.providers import OPENAI_ACCOUNT, ProviderError

fixture = "synthetic-clipboard-test"
calls = []
errors = []

def save_credential(account, value):
    calls.append((account, value))
    if len(calls) == 1:
        raise ProviderError("Test store unavailable.")

desktop.save_credential = save_credential
controller.fatal.connect(errors.append)
window.setProperty("page", "settings")
app.processEvents()
field = window.findChild(QObject, "openAIKeyField")
paste = window.findChild(QObject, "pasteOpenAIKey")
save = window.findChild(QObject, "saveOpenAIKey")
assert not save.property("enabled")

app.clipboard().setText(fixture)
field.forceActiveFocus()
QTest.keyClick(window, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
assert field.property("text") == fixture

field.setProperty("text", "previous-entry")
assert QMetaObject.invokeMethod(paste, "clicked")
assert field.property("text") == fixture
assert field.property("displayText") != fixture
assert save.property("enabled")

assert QMetaObject.invokeMethod(save, "clicked")
assert errors == ["Test store unavailable."]
assert field.property("text") == fixture

assert QMetaObject.invokeMethod(save, "clicked")
assert calls == [(OPENAI_ACCOUNT, fixture), (OPENAI_ACCOUNT, fixture)]
assert not field.property("text")
assert not save.property("enabled")
""")
