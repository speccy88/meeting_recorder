"""Application storage paths and preferences."""

from pathlib import Path
from threading import RLock

from platformdirs import user_data_path
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_SETTINGS_LOCK = RLock()


def data_directory(path: str | Path | None = None) -> Path:
    root = Path(path).expanduser() if path else user_data_path("Meeting Recorder", appauthor=False)
    return root.resolve()


class Preferences(BaseModel):
    model_config = ConfigDict(extra="ignore")

    language: str = "en"
    theme: str = "system"
    offline: bool = True
    meeting_detection: bool = False
    transcription_model: str = "gpt-transcribe"
    analysis_model: str = "gpt-6.2-sol"
    embedding_model: str = "text-embedding-3-small"
    embedding_provider: str = "llama.cpp"
    search_mode: str = "hybrid"
    monthly_budget_usd: float = Field(default=5, ge=0)
    usd_to_cad: float | None = Field(default=None, gt=0)
    exchange_rate_date: str = ""


def load_preferences(root: Path) -> Preferences:
    with _SETTINGS_LOCK:
        path = root / "preferences.json"
        if path.is_file():
            try:
                return Preferences.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValidationError):
                pass
        return Preferences()


def save_preferences(root: Path, preferences: Preferences) -> None:
    with _SETTINGS_LOCK:
        root.mkdir(parents=True, exist_ok=True)
        path = root / "preferences.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(preferences.model_dump_json(indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
