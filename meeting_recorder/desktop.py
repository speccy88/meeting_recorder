"""Qt desktop controller. Recording and inference use independent worker processes."""

# ruff: noqa: BLE001
# Qt slot boundaries report failures without unwinding through the event loop.

from __future__ import annotations

import logging
import platform
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from pathlib import Path

from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import __version__, archive, integrations, media, presentation, recording
from .exports import export_notes, export_transcript, plain_notes
from .jobs import Jobs, Worker
from .library import Library
from .live import BufferedTranscriber
from .paths import load_preferences, save_preferences
from .providers import (
    OPENAI_ACCOUNT,
    REMOTE_ACCOUNT,
    ProviderError,
    load_settings,
    save_credential,
    save_settings,
)
from .search import Search

_LOG = logging.getLogger(__name__)


def _has_ffmpeg():
    try:
        media.ffmpeg_path()
        return True
    except (OSError, RuntimeError):
        return False


class Desktop(QObject):
    stateChanged = Signal()
    operationCompleted = Signal(object, object)
    message = Signal(str)
    fatal = Signal(str)

    def __init__(self, root: Path, *, run_worker: bool = True):
        super().__init__()
        self.root = root
        self.library = Library(root)
        self.jobs = Jobs(root)
        self.preferences = load_preferences(root)
        self.worker = Worker(root) if run_worker else None
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="meeting-file")
        self._recorder = None
        self._live = None
        self._known_active_apps = set()
        self._search_job = ""
        self._pending_seek = None
        self._playing_meeting = ""
        self._export_result = None
        self._staged_merge = None
        self._pending_delivery = None
        self._job_snapshot = None
        self._audio_operation = False
        self._speaker = None

        self.audio = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.player.positionChanged.connect(self._playback_progress)
        self.player.durationChanged.connect(self._playback_progress)
        self.player.playbackStateChanged.connect(self._playback_progress)
        self.player.mediaStatusChanged.connect(self._playback_progress)
        self.player.errorOccurred.connect(self._playback_error)
        self.slide_capture = presentation.SlideCapture(self)
        self.slide_capture.error.connect(self.fatal)
        self.slide_capture.active_changed.connect(lambda active: self._set(slidesActive=active))
        self.slide_capture.slide_saved.connect(lambda *_: self.refresh_slides())
        self.operationCompleted.connect(self._complete)

        self._state = {
            "meetings": [],
            "prompts": [],
            "jobs": [],
            "selected": {},
            "revisions": [],
            "revision": "",
            "segments": [],
            "results": [],
            "recording": {"state": "idle", "elapsed_ms": 0, "levels": {}},
            "recordingId": "",
            "devices": {"microphones": [], "system": []},
            "hits": [],
            "playback": {},
            "preferences": self.preferences.model_dump(mode="json"),
            "processing": load_settings(root).model_dump(mode="json"),
            "usage": self.jobs.usage(),
            "diagnostics": {
                "version": __version__,
                "platform": platform.platform(),
                "python": platform.python_version(),
                "data": str(root),
                "ffmpeg": _has_ffmpeg(),
            },
            "busy": False,
            "merge": "",
            "delivery": "",
            "calendar": [],
            "slideSources": [],
            "slides": [],
            "slidesActive": False,
            "live": {"state": "idle", "segments": []},
            "meetingSuggestion": "",
        }
        self.refresh()
        if run_worker:
            for meeting in self._state["meetings"]:
                try:
                    recording.recover_recording(self.library.media_dir(meeting["id"]))
                except (OSError, ValueError):
                    _LOG.warning("Could not recover a recording manifest.")
        if self.worker is not None:
            self.worker.start()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(150)

    @Property("QVariantMap", notify=stateChanged)
    def state(self):
        return self._state

    def _set(self, **changes):
        if any(self._state.get(key) != value for key, value in changes.items()):
            self._state.update(changes)
            self.stateChanged.emit()

    def _fail(self, operation: str, error: Exception):
        _LOG.warning("%s failed (%s)", operation, type(error).__name__)
        if isinstance(error, (ValueError, RuntimeError, FileNotFoundError, PermissionError, ProviderError)):
            self.fatal.emit(str(error))
        else:
            self.fatal.emit(f"{operation}: {type(error).__name__}")

    def _background(self, operation, on_done, *, busy: bool = True):
        if busy and self._state["busy"]:
            self.message.emit("Another library operation is running.")
            return
        if busy:
            self._set(busy=True)
        future = self.pool.submit(operation)

        def finished(done):
            try:
                exception = done.exception()
                self.operationCompleted.emit((on_done, busy), exception if exception else done.result())
            except RuntimeError:
                pass

        future.add_done_callback(finished)

    @Slot(object, object)
    def _complete(self, action, value):
        done, busy = action
        if busy:
            self._set(busy=False)
        if isinstance(value, Exception):
            self._fail("Operation", value)
        else:
            done(value)

    def _poll(self):
        if self._live is not None:
            captions = self._live.poll()
            self._set(live=captions)
            if captions.get("state") in {"completed", "failed", "cancelled"}:
                self._live.close()
                self._live = None
                self.refresh()
        if self._recorder is not None:
            try:
                status = self._recorder.poll()
                self._set(recording=status)
            except Exception as error:
                self._fail("Recording", error)
        tick = getattr(self, "_tick", 0) + 1
        self._tick = tick
        if tick % 100 == 0 and self.preferences.meeting_detection and self._recorder is None:
            self._background(recording.devices, self._detect_meeting, busy=False)
        if tick % 7:
            return
        try:
            jobs = self.jobs.list()
            if jobs != self._job_snapshot:
                self._job_snapshot = jobs
                self.refresh(jobs)
            if self._search_job:
                job = self.jobs.get(self._search_job)
                if job and job.get("status") in {"completed", "failed", "cancelled"}:
                    self._search_job = ""
                    if job.get("status") in {"completed"}:
                        result = job.get("result") or []
                        self._set(hits=result.get("hits", []) if isinstance(result, dict) else result)
                        if isinstance(result, dict) and result.get("degraded"):
                            self.message.emit(result["degraded"])
                    else:
                        self.message.emit("Semantic search was unavailable. Showing keyword matches.")
        except Exception as error:
            _LOG.debug("Refresh failed (%s)", type(error).__name__)

    def refresh(self, jobs=None):
        meeting_id = self._state["selected"].get("id", "")
        self._set(meetings=self.library.meetings(), prompts=self.library.prompts(),
                  jobs=self.jobs.list() if jobs is None else jobs, usage=self.jobs.usage())
        if meeting_id:
            self._load_meeting(meeting_id, self._state["revision"])

    def _load_meeting(self, meeting_id: str, selected_revision: str = ""):
        try:
            meeting = self.library.get_meeting(meeting_id)
        except KeyError:
            self._set(selected={}, revisions=[], revision="", segments=[], results=[])
            return
        revisions = self.library.transcripts(meeting_id)
        revision_ids = {value["id"] for value in revisions}
        if selected_revision not in revision_ids:
            original = next((value for value in revisions if value.get("kind") == "original"), None)
            selected_revision = (original or revisions[0])["id"] if revisions else ""
        results = self.library.results(meeting_id)
        enriched = []
        for value in results:
            output = value.get("output") or {}
            enriched.append(value | {"display": plain_notes(output)})
        self._set(selected=meeting, revisions=revisions, revision=selected_revision,
                  segments=self.library.segments(selected_revision) if selected_revision else [],
                  results=enriched, slides=presentation.list_slides(self.library.slides_dir(meeting_id)))

    @Slot(str)
    def select_meeting(self, meeting_id):
        if self._state["selected"].get("id") == meeting_id:
            return
        self.player.stop()
        self._load_meeting(meeting_id)

    @Slot(str)
    def select_revision(self, revision):
        meeting_id = self._state["selected"].get("id")
        if meeting_id:
            self._load_meeting(meeting_id, revision)

    def _detect_meeting(self, sources):
        applications = {str(name) for name in sources.get("active_apps", [])}
        new = sorted(applications - self._known_active_apps)
        self._known_active_apps = applications
        if new:
            self._set(meetingSuggestion=new[0])
            self.message.emit(f"{new[0]} is using the microphone. Open Recording to start a meeting.")

    @Slot()
    def refresh_devices(self):
        self._background(recording.devices, lambda result: self._set(devices=result), busy=False)

    @Slot(bool)
    def live_transcription(self, authorized):
        if not self._recorder or self._live is not None:
            return
        try:
            self._live = BufferedTranscriber(self.root, self._state["recordingId"],
                                             model=self.preferences.transcription_model,
                                             tracks=tuple(self._recorder.selections), authorized=authorized)
            self._live.start()
            self._set(live={"state": "running", "segments": []})
        except Exception as error:
            self._live = None
            self._fail("Live transcription", error)

    @Slot()
    def cancel_live(self):
        if self._live is not None:
            self._live.cancel()

    @Slot(str, str, str, bool)
    def start_recording(self, title, microphone, system, consent):
        if not consent or self._recorder is not None:
            return
        if microphone == "off" and system == "off":
            self.message.emit("Choose at least one audio source.")
            return
        meeting_id = self.library.create_meeting(title.strip() or "Untitled meeting")
        recorder = recording.Recorder(self.library.media_dir(meeting_id),
                                      microphone=microphone or None, system=system or None)
        self._recorder = recorder
        self._set(recordingId=meeting_id, recording={"state": "starting", "elapsed_ms": 0, "levels": {}})
        try:
            if self.worker is not None:
                self.worker.set_recording_active(True)
            recorder.start()
        except Exception as error:
            self._recorder = None
            if self.worker is not None:
                self.worker.set_recording_active(False)
            recorder.close()
            self._set(recordingId="", recording={"state": "error", "elapsed_ms": 0, "levels": {}})
            self._fail("Start recording", error)
        self.refresh()

    @Slot(str)
    def recording_action(self, action):
        recorder = self._recorder
        if recorder is None:
            return
        try:
            if action == "stop":
                self.slide_capture.stop()
                recorder.stop()
                if self._live is not None:
                    self._live.stop()
                self._set(recording=recorder.poll())
                recorder.close()
                self._recorder = None
                if self.worker is not None:
                    self.worker.set_recording_active(False)
                self._load_meeting(self._state["recordingId"])
                self._set(recordingId="")
                self.refresh()
            elif action == "pause":
                recorder.pause()
            elif action == "resume":
                recorder.resume()
        except Exception as error:
            self._fail("Recording", error)

    @Slot()
    def refresh_slide_sources(self):
        try:
            self._set(slideSources=self.slide_capture.sources())
        except (OSError, RuntimeError, ValueError) as error:
            self._fail("Select slide source", error)

    @Slot(str, int, bool)
    def capture_slides(self, source, index, confirmed):
        meeting_id = self._state["recordingId"]
        if not meeting_id or not confirmed:
            return
        try:
            def timeline():
                current = self._state["recording"]
                return current.get("elapsed_ms") if current.get("state") == "recording" else None

            self.slide_capture.start(source, index, self.library.slides_dir(meeting_id), timeline,
                                     confirmed=confirmed)
        except (OSError, RuntimeError, ValueError) as error:
            self._fail("Capture slides", error)

    @Slot()
    def stop_slides(self):
        self.slide_capture.stop()

    def refresh_slides(self):
        meeting_id = self._state["selected"].get("id")
        if meeting_id:
            self._set(slides=presentation.list_slides(self.library.slides_dir(meeting_id)))

    @Slot(str)
    def recognize_slide(self, path):
        selected = next((slide["path"] for slide in self._state["slides"] if slide["path"] == path), None)
        if selected is not None:
            self._background(lambda: presentation.ocr_slide(Path(selected)), lambda _: self.refresh_slides())

    @Slot(QUrl)
    def import_media(self, url):
        if self._state["busy"]:
            return
        source = Path(url.toLocalFile())
        meeting_id = self.library.create_meeting(source.stem)

        def imported(_):
            self.refresh()
            self._load_meeting(meeting_id)
            self.message.emit("Recording imported.")

        def run():
            try:
                return media.import_recording(source, self.library.media_dir(meeting_id))
            except Exception:
                self.library.delete_meeting(meeting_id)
                raise

        self._background(run, imported)

    @Slot()
    def playback_toggle(self):
        meeting_id = self._state["selected"].get("id")
        if not meeting_id or self._state["selected"].get("audio_deleted"):
            return
        if meeting_id != self._playing_meeting or self.player.source().isEmpty():
            self._prepare_playback(meeting_id, 0)
        elif self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    @Slot(int)
    def seek(self, timestamp):
        meeting_id = self._state["selected"].get("id")
        if not meeting_id:
            return
        if meeting_id != self._playing_meeting or self.player.source().isEmpty():
            self._prepare_playback(meeting_id, timestamp)
        else:
            self.player.setPosition(timestamp)

    def _prepare_playback(self, meeting_id, timestamp):
        if self._audio_operation:
            return
        self._audio_operation = True
        directory = self.library.media_dir(meeting_id)

        def render():
            try:
                return media.playback_path(directory)
            except Exception as error:
                return error

        def loaded(result):
            self._audio_operation = False
            if isinstance(result, Exception):
                self._fail("Playback", result)
            elif self._state["selected"].get("id") == meeting_id:
                self._playing_meeting = meeting_id
                self._pending_seek = timestamp
                self.player.setSource(QUrl.fromLocalFile(str(result)))
                self.player.play()

        self._background(render, loaded, busy=False)

    def _playback_progress(self, *_):
        if self._pending_seek is not None and self.player.duration():
            timestamp, self._pending_seek = self._pending_seek, None
            self.player.setPosition(timestamp)
        self._set(playback={"position": self.player.position(), "duration": self.player.duration(),
                            "playing": self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState})

    def _playback_error(self, *_):
        self.fatal.emit(self.player.errorString())

    @Slot(float)
    def volume(self, value):
        self.audio.setVolume(max(0.0, min(1.0, value)))

    @Slot(str)
    def rename_meeting(self, title):
        meeting_id = self._state["selected"].get("id")
        if meeting_id and title.strip():
            try:
                self.library.rename_meeting(meeting_id, title.strip())
                self.refresh()
            except Exception as error:
                self._fail("Rename", error)

    @Slot(str)
    def remove(self, what):
        meeting_id = self._state["selected"].get("id")
        if not meeting_id or meeting_id == self._state["recordingId"] or self._audio_operation:
            return
        if self._playing_meeting == meeting_id:
            self.player.stop()
            self.player.setSource(QUrl())
            self._playing_meeting = ""
        try:
            if what == "audio":
                self.library.delete_audio(meeting_id)
            else:
                self.library.delete_meeting(meeting_id)
                self.jobs.delete_for_meeting(meeting_id)
                self._set(selected={}, revisions=[], revision="", segments=[], results=[])
            media.clear_cache(self.library.media_dir(meeting_id))
            self.refresh()
        except Exception as error:
            self._fail("Delete", error)

    @Slot(str, str, str, str, str, str)
    def save_prompt(self, prompt_id, name, instructions, headings, language, example):
        try:
            self.library.save_prompt(name.strip(), instructions.strip(), example=example.strip(),
                                     headings=[line.strip() for line in headings.splitlines() if line.strip()],
                                     language=language, prompt_id=prompt_id or None)
            self.refresh()
            self.message.emit("Prompt saved.")
        except Exception as error:
            self._fail("Save prompt", error)

    @Slot(str)
    def delete_prompt(self, prompt_id):
        if prompt_id:
            try:
                self.library.delete_prompt(prompt_id)
                self.refresh()
            except Exception as error:
                self._fail("Delete prompt", error)

    @Slot(str, str, str)
    def edit_segment(self, segment_id, replacement, speaker):
        meeting = self._state["selected"]
        items = self._state["segments"]
        if not meeting or not replacement.strip():
            return
        try:
            fields = ("start_ms", "end_ms", "text", "track", "language", "speaker")
            segments = [
                {key: entry[key] for key in fields if key in entry}
                | ({"text": replacement.strip(), "speaker": speaker.strip()} if entry["id"] == segment_id else {})
                for entry in items
            ]
            revision = self.library.add_transcript(
                meeting["id"], segments, model="manual", parent_id=self._state["revision"], kind="edited"
            )
            self._load_meeting(meeting["id"], revision)
        except Exception as error:
            self._fail("Edit transcript", error)

    @Slot(str)
    def diarize(self, identifier):
        meeting_id = self._state["selected"].get("id")
        if meeting_id and identifier and not self._state["selected"].get("audio_deleted"):
            self._enqueue("diarize", {"meeting_id": meeting_id, "provider": "pyannote", "revision_id": identifier})

    @Slot(str)
    def speak_result(self, identifier):
        from PySide6.QtCore import QLocale
        from PySide6.QtTextToSpeech import QTextToSpeech

        result = next((item for item in self._state["results"] if item["id"] == identifier), None)
        if not result:
            return
        if self._speaker is None:
            if not QTextToSpeech.availableEngines():
                self.message.emit("No system speech engine is installed.")
                return
            self._speaker = QTextToSpeech(self)
        if self._speaker.state() == QTextToSpeech.State.Speaking:
            self._speaker.stop()
            return
        locale = QLocale("fr_CA" if (result.get("prompt") or {}).get("language") == "fr" else "en_CA")
        if locale in self._speaker.availableLocales():
            self._speaker.setLocale(locale)
        self._speaker.say(result["display"])

    @Slot(str, str, bool)
    def transcribe(self, provider, model, authorized):
        if self._state["selected"].get("audio_deleted"):
            self.message.emit("This meeting’s audio has been deleted.")
            return
        meeting_id = self._state["selected"].get("id")
        if meeting_id:
            self._enqueue("transcribe", {"meeting_id": meeting_id, "provider": provider, "model": model},
                          authorized)

    @Slot(str, str, str, str, bool)
    def analyze(self, provider, model, prompt_id, question, authorized):
        meeting_id = self._state["selected"].get("id")
        revision = self._state["revision"]
        if not meeting_id or not revision:
            self.message.emit("Transcribe this meeting first.")
            return
        prompt = next((item for item in self._state["prompts"] if item["id"] == prompt_id), None)
        if prompt is None:
            self.message.emit("Choose or create a prompt.")
            return
        kind = "ask" if question.strip() else "notes"
        payload = {"meeting_id": meeting_id, "revision_id": revision, "prompt": prompt,
                   "provider": provider, "model": model, "question": question.strip() or None}
        self._enqueue(kind, payload, authorized)

    def _enqueue(self, kind, payload, authorized=False):
        provider = payload.get("provider")
        if provider in {"openai", "remote"} and (self.preferences.offline or not authorized):
            self.message.emit("Disable offline mode and authorize this request to use a remote provider.")
            return ""
        try:
            identifier = self.jobs.enqueue(kind, payload, remote_authorized=authorized)
            self.refresh()
            self.message.emit("Added to processing queue.")
            return identifier
        except Exception as error:
            self._fail("Queue request", error)
            return ""

    @Slot(bool)
    def queue_index(self, authorized):
        provider = self.preferences.embedding_provider
        payload = {"provider": provider}
        if provider in {"openai", "remote"}:
            meeting_id = self._state["selected"].get("id")
            if not meeting_id:
                self.message.emit("Select a meeting before indexing with a remote provider.")
                return
            payload["meeting_id"] = meeting_id
        self._enqueue("index", payload, authorized)

    @Slot(bool)
    def background_embedding(self, enabled):
        provider = self.preferences.embedding_provider
        meeting_id = self._state["selected"].get("id")
        if provider not in {"openai", "remote"} or not meeting_id:
            self.message.emit("Select a meeting and a remote embedding provider.")
            return
        if enabled and self.preferences.offline:
            self.message.emit("Turn off Offline mode to enable remote embedding.")
            return
        self.jobs.set_embedding_authorization(meeting_id, provider, enabled)
        settings = load_settings(self.root)
        if enabled:
            settings.auto_embedding_provider = provider
            settings.auto_embedding_remote_authorized = True
            save_settings(self.root, settings)
            self._set(processing=settings.model_dump(mode="json"))
        self.message.emit("Background embedding enabled for this meeting." if enabled else "Background authorization removed.")

    @Slot(str, str, bool, str, bool)
    def search(self, query, mode, scoped, reranker, authorized):
        self._search_job = ""
        if not query.strip():
            self._set(hits=[])
            return
        meeting_id = self._state["selected"].get("id") if scoped else None
        try:
            selected = self._state["revision"] if scoped else None
            hits = Search(self.library).search(query, mode="bm25", meeting_id=meeting_id, revision_id=selected)
            self._set(hits=hits)
            provider = self.preferences.embedding_provider
            if mode != "bm25":
                self._search_job = self._enqueue(
                    "search", {"query": query, "mode": mode, "meeting_id": meeting_id, "revision_id": selected,
                               "embedding_provider": provider, "reranker": reranker},
                    authorized,
                )
        except Exception as error:
            self._fail("Search", error)

    @Slot(str, str, int)
    def open_hit(self, meeting_id, revision_id, time_ms):
        self.select_meeting(meeting_id)
        if revision_id:
            self.select_revision(revision_id)
        self.seek(time_ms)

    @Slot(str, str)
    def queue_action(self, action, job_id):
        try:
            if action == "cancel":
                self.jobs.cancel(job_id)
            elif action == "retry":
                self.jobs.retry(job_id)
            self.refresh()
        except Exception as error:
            self._fail("Update job", error)

    @Slot(str, str)
    def preference(self, key, value):
        choices = {"language": {"en", "fr"}, "theme": {"system", "light", "dark"},
                   "embedding_provider": {"llama.cpp", "openai", "remote"},
                   "offline": {"true", "false"}, "meeting_detection": {"true", "false"}}
        if key in choices and value not in choices[key]:
            return
        if key not in type(self.preferences).model_fields:
            return
        update = value == "true" if key in {"offline", "meeting_detection"} else value
        if key == "usd_to_cad" and not value:
            update = None
        try:
            self.preferences = type(self.preferences).model_validate(self.preferences.model_dump() | {key: update})
            save_preferences(self.root, self.preferences)
            self._set(preferences=self.preferences.model_dump(mode="json"))
        except Exception as error:
            self._fail("Save preference", error)

    @Slot()
    def fetch_exchange_rate(self):
        if self.preferences.offline:
            self.message.emit("Turn off Offline mode to fetch currency rates.")
            return

        def fetch():
            import httpx

            with httpx.Client(timeout=9, trust_env=False) as client:
                response = client.get("https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json",
                                      params={"recent": 5})
                response.raise_for_status()
            entries = response.json()["observations"]
            record = next(entry for entry in reversed(entries) if entry.get("FXUSDCAD", {}).get("v"))
            return float(record["FXUSDCAD"]["v"]), record["d"]

        def loaded(result):
            rate, observed_at = result
            self.preferences = type(self.preferences).model_validate(self.preferences.model_dump() |
                {"usd_to_cad": rate, "exchange_rate_date": observed_at})
            save_preferences(self.root, self.preferences)
            self._set(preferences=self.preferences.model_dump(mode="json"), usage=self.jobs.usage())

        self._background(fetch, loaded)

    @Slot(str, result=bool)
    def save_openai_key(self, value):
        value = value.strip()
        if not value or any(character.isspace() for character in value):
            self.fatal.emit("Paste only the OpenAI API key, without spaces or other text.")
            return False
        try:
            save_credential(OPENAI_ACCOUNT, value)
        except ProviderError as error:
            self._fail("Save OpenAI credential", error)
            return False
        self.message.emit("OpenAI key saved in the system credential store.")
        return True

    @Slot(str)
    def save_remote_key(self, value):
        try:
            save_credential(REMOTE_ACCOUNT, value)
            self.message.emit("Remote credential saved to the system credential store.")
        except Exception:
            self.fatal.emit("The operating system credential store is unavailable.")

    @Slot(str, str)
    def processing_preference(self, key, value):
        if key == "offline":
            return
        try:
            settings = load_settings(self.root)
            if key not in type(settings).model_fields:
                return
            if key == "embedding_dimensions" and not value:
                value = 0
            settings = type(settings).model_validate(settings.model_dump() | {key: value})
            save_settings(self.root, settings)
            self._set(processing=settings.model_dump(mode="json"))
        except Exception as error:
            self._fail("Save processing preference", error)

    @Slot(str, str)
    def integration_key(self, kind, credential):
        try:
            integrations.save_integration_credential(kind, credential)
            self.message.emit("Integration credential saved.")
        except Exception:
            self.fatal.emit("The operating system credential store is unavailable.")

    @Slot(str, str, str, str)
    def stage_delivery(self, kind, destination, task, due_date):
        if self.preferences.offline:
            self.message.emit("Turn off Offline mode to deliver meeting content.")
            return
        selected = self._state["selected"]
        notes = next((entry for entry in self._state["results"] if not entry.get("question")), None)
        if not selected or not notes:
            self.message.emit("Generate meeting notes before sending them.")
            return
        body = notes["display"]
        try:
            if kind == "todoist":
                delivery = integrations.prepare_todoist(task, project_id=destination, due_date=due_date)
            elif kind == "notion":
                delivery = integrations.prepare_notion(destination, selected["title"], body)
            elif kind == "webhook":
                delivery = integrations.prepare_webhook(destination, selected["title"], body)
            else:
                return
            self._pending_delivery = delivery
            self._set(delivery=delivery.preview)
        except Exception as error:
            self._fail("Prepare delivery", error)

    @Slot(bool)
    def confirm_delivery(self, accepted):
        delivery, self._pending_delivery = self._pending_delivery, None
        self._set(delivery="")
        if not accepted or not delivery:
            return

        def deliver():
            token = integrations.integration_credential(delivery.kind)
            return integrations.send(delivery, token, confirmed=True, offline=load_preferences(self.root).offline)

        self._background(deliver, lambda _: self.message.emit("Delivery completed."))

    @Slot(str)
    def read_calendar(self, kind):
        from datetime import datetime, timedelta

        if self.preferences.offline:
            self.message.emit("Turn off Offline mode to connect to a calendar.")
            return
        start = datetime.now(UTC)
        end = start + timedelta(days=7)

        def fetch():
            token = integrations.integration_credential(kind)
            return integrations.read_calendar(kind, token, start, end, offline=load_preferences(self.root).offline)

        self._background(fetch, lambda events: self._set(calendar=events))

    @Slot(QUrl, str, str)
    def transfer_library(self, url, action, password):
        path = Path(url.toLocalFile())
        if action == "export":
            self._background(lambda: archive.export_library(self.library, path, password=password or None),
                             lambda _: self.message.emit("Library exported."))
        elif action in {"merge", "restore"}:
            def previewed(summary):
                self._staged_merge = (path, action, password or None)
                labels = {"additions": "New meetings", "updates": "Updated meetings", "deletions": "Deleted meetings",
                          "audio_deletions": "Audio removals", "media": "Media files"}
                lines = [f"{label}  {summary[key]}" for key, label in labels.items()]
                conflicts = summary.get("conflicts", [])
                if conflicts:
                    titles = {entry["id"]: entry["title"] for entry in self._state["meetings"]}
                    prompts = {entry["id"]: entry["name"] for entry in self._state["prompts"]}
                    lines.extend(f"Conflicting {item['kind']}: {titles.get(item['id']) or prompts.get(item['id']) or item['id']}"
                                 for item in conflicts[:12])
                    if len(conflicts) > 12:
                        lines.append(f"Additional conflicts: {len(conflicts) - 12}")
                self._set(merge="\n".join(lines))

            self._background(lambda: archive.preview_merge(self.library, path, password=password or None), previewed)

    @Slot(bool)
    def confirm_transfer(self, accepted):
        staged, self._staged_merge = self._staged_merge, None
        self._set(merge="")
        if not accepted or not staged:
            return
        path, action, password = staged
        command = archive.restore_library if action == "restore" else archive.merge_library

        def complete(summary):
            self.refresh()
            self.message.emit("Library transferred.")

        self._background(lambda: command(self.library, path, password=password), complete)

    @Slot(QUrl, str, str)
    def export_content(self, url, kind, result_id):
        meeting = self._state["selected"]
        if not meeting:
            return
        path = Path(url.toLocalFile())
        if kind == "audio":
            call = lambda: media.export_audio(self.library.media_dir(meeting["id"]), path)
        elif kind == "transcript":
            segments = self._state["segments"]
            call = lambda: export_transcript(path, meeting["title"], segments)
        else:
            selected = next((value for value in self._state["results"] if value["id"] == result_id), None)
            if selected is None:
                return
            call = lambda: export_notes(path, meeting["title"], selected["output"])
        self._background(call, lambda _: self.message.emit("Export complete."))

    @Slot()
    def shutdown(self):
        self.timer.stop()
        self.slide_capture.stop()
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None
        if self._live is not None:
            self._live.stop()
            self._live.close()
            self._live = None
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.worker is not None:
            self.worker.stop()
        if self._speaker is not None:
            self._speaker.stop()


def run_desktop(root: Path, *, smoke_test: bool = False) -> int:
    QQuickStyle.setStyle("Fusion")
    app = QApplication(["meeting-recorder"])
    app.setApplicationName("Meeting Recorder")
    app.setApplicationVersion(__version__)
    controller = Desktop(root, run_worker=not smoke_test)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("recorderApp", controller)
    app.aboutToQuit.connect(controller.shutdown)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).parent / "qml" / "Main.qml")))
    if not engine.rootObjects():
        controller.shutdown()
        return 1
    window = engine.rootObjects()[0]
    tray_menu = tray = None
    if not smoke_test and QSystemTrayIcon.isSystemTrayAvailable():
        tray_menu = QMenu()
        tray_menu.addAction("Show Meeting Recorder", lambda: (window.show(), window.requestActivate()))
        tray_menu.addAction("Pause recording", lambda: controller.recording_action("pause"))
        tray_menu.addAction("Resume recording", lambda: controller.recording_action("resume"))
        tray_menu.addAction("Stop recording", lambda: controller.recording_action("stop"))
        tray_menu.addSeparator()
        tray_menu.addAction("Quit", window.close)
        tray = QSystemTrayIcon(app)
        tray.setContextMenu(tray_menu)

        notified_app = ""

        def update_tray():
            nonlocal notified_app
            suggestion = controller.state.get("meetingSuggestion")
            if suggestion and suggestion != notified_app:
                notified_app = suggestion
                tray.showMessage("Meeting Recorder", f"{suggestion} is using the microphone.")
            active = bool(controller.state["recordingId"])
            tooltip = "Meeting Recorder · Recording" if active else "Meeting Recorder"
            if tray.toolTip() != tooltip:
                tray.setToolTip(tooltip)
                tray.setIcon(_tray_icon(active))

        controller.stateChanged.connect(update_tray)
        tray.activated.connect(lambda reason: window.show() if reason == QSystemTrayIcon.Trigger else None)
        update_tray()
        tray.show()
    if smoke_test:
        import apsw

        from .search import _load_vec

        memory = apsw.Connection(":memory:")
        try:
            _load_vec(memory)
            version = memory.execute("SELECT vec_version()").get
            print(f"SQLite vector extension {version} loaded.")
        finally:
            memory.close()
        QTimer.singleShot(700, app.quit)
    exit_code = app.exec()
    if tray is not None:
        tray.hide()
    import shiboken6

    shiboken6.delete(engine)
    return exit_code


def _tray_icon(recording: bool) -> QIcon:
    pixmap = QPixmap(44, 44)
    pixmap.fill(QColor("transparent"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor("#d74550" if recording else "#1b756b"))
    painter.setPen(QPen(QColor("transparent")))
    painter.drawRoundedRect(2, 2, 40, 40, 11, 11)
    painter.setBrush(QColor("#ffffff"))
    for x, height in ((12, 10), (18, 22), (24, 17), (30, 8)):
        painter.drawRoundedRect(x, (44 - height) // 2, 3, height, 1, 1)
    painter.end()
    return QIcon(pixmap)
