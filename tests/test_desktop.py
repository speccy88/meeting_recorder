from __future__ import annotations

import os
import subprocess
import sys


def test_qml_keeps_selected_recording_device_and_supports_either_input(tmp_path):
    script = """
import sys
from pathlib import Path
from PySide6.QtCore import QObject, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtWidgets import QApplication
from meeting_recorder.desktop import Desktop

app = QApplication([])
controller = Desktop(Path(sys.argv[1]), run_worker=False)
controller._set(devices={
    "microphones":[{"id":"usb-example","name":"USB desk microphone"}],
    "system":[{"id":"teams-example","name":"Teams process"}],
})
engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("recorderApp", controller)
engine.load(QUrl.fromLocalFile(str(Path("meeting_recorder/qml/Main.qml").resolve())))
window = engine.rootObjects()[0]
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

controller.shutdown()
import shiboken6
shiboken6.delete(engine)
"""
    environment = os.environ.copy()
    environment["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, env=environment, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
