"""Wire payloads shared by the local API and the desktop."""

from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

Item = TypeVar("Item")
CaptureLevel = Literal["deny", "usage", "title", "content"]
MediaState = Literal["available", "not_saved", "expired", "purged", "unavailable"]


@dataclass(frozen=True)
class Observation:
    id: int
    session: str
    display: str
    image: str | None
    start_ms: int
    end_ms: int
    width: int | None
    height: int | None
    status: str = "pending"
    attempts: int = 0
    text: str = ""
    result: str = "{}"
    error: str = ""
    elapsed_ms: float | None = None
    app_name: str | None = None
    window_title: str | None = None
    ui_text: str | None = None
    trigger_kind: Literal["window_change", "click", "input_idle", "scroll_idle", "idle", "timer"] | None = None
    ocr_decision: Literal["run", "skip"] | None = None
    capture_level: CaptureLevel = "content"
    media_state: MediaState = "available"
    redaction_version: int = 0
    policy_revision: int = 0


@dataclass(frozen=True)
class Health:
    status: Literal["ready", "scaffold"]
    version: str


@dataclass(frozen=True)
class CaptureState:
    state: Literal["stopped", "running", "draining"]
    error: str | None = None
    paused: bool = False
    pause_reason: Literal["game", "manual"] | None = None
    paused_app: str | None = None


@dataclass(frozen=True)
class Segment:
    id: str
    start_ms: int
    end_ms: int
    app_name: str | None
    window_title: str | None
    state: Literal["foreground", "unknown"]


@dataclass(frozen=True)
class Frame:
    id: int
    start_ms: int
    end_ms: int
    width: int | None
    height: int | None
    ocr_status: str
    app_name: str | None
    window_title: str | None
    display: str | None = None
    capture_level: CaptureLevel = "content"
    media_state: MediaState = "available"


@dataclass(frozen=True, init=False)
class FrameDetail(Frame):
    ui_text: str | None
    ocr_text: str
    trigger_kind: str | None
    ocr_decision: str | None
    error: str
    redaction_version: int
    policy_revision: int

    def __init__(self, id, start_ms, end_ms, width, height, ocr_status, app_name, window_title,
                 ui_text, ocr_text, trigger_kind, ocr_decision, error, display=None,
                 capture_level="content", media_state="available", redaction_version=0, policy_revision=0):
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "start_ms", start_ms)
        object.__setattr__(self, "end_ms", end_ms)
        object.__setattr__(self, "width", width)
        object.__setattr__(self, "height", height)
        object.__setattr__(self, "ocr_status", ocr_status)
        object.__setattr__(self, "app_name", app_name)
        object.__setattr__(self, "window_title", window_title)
        object.__setattr__(self, "display", display)
        object.__setattr__(self, "ui_text", ui_text)
        object.__setattr__(self, "ocr_text", ocr_text)
        object.__setattr__(self, "trigger_kind", trigger_kind)
        object.__setattr__(self, "ocr_decision", ocr_decision)
        object.__setattr__(self, "error", error)
        object.__setattr__(self, "capture_level", capture_level)
        object.__setattr__(self, "media_state", media_state)
        object.__setattr__(self, "redaction_version", redaction_version)
        object.__setattr__(self, "policy_revision", policy_revision)


@dataclass(frozen=True)
class Page(Generic[Item]):
    items: list[Item]
    next_cursor: str | None


@dataclass(frozen=True)
class SearchHit:
    frame: Frame
    source: Literal["app", "title", "uia", "ocr"]
    snippet: str


@dataclass(frozen=True)
class Day:
    date: str
    timezone: str


@dataclass(frozen=True)
class McpState:
    enabled: bool
    url: str | None = None


@dataclass(frozen=True)
class ApiError:
    code: str
    message: str
