"""Pydantic schemas for HTTP requests, SSE events, structured LLM plans, and responses."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator


PlatformType = Literal["mobile", "pc"]
ModeType = Literal["offline", "llm"]
ToolActionType = Literal["audit", "delta", "impact"]
OutcomeActionType = Literal[
    "audit",
    "delta",
    "impact",
    "ask_platform",
    "need_profile",
    "clarify_target",
    "clarify_conflict",
]
RunStateType = Literal[
    "accepted",
    "planned",
    "running",
    "completed",
    "clarification",
    "failed",
    "cancelled",
]
EventType = Literal[
    "accepted",
    "planned",
    "tool_started",
    "tool_finished",
    "completed",
    "clarification",
    "failed",
    "cancelled",
]


class DebugOptions(BaseModel):
    """Controlled fault and latency drill options for testing and live fault replay."""

    model_config = ConfigDict(extra="forbid")

    delay_ms: int = Field(default=0, ge=0, le=30000)
    fault: Literal["tool_timeout", "corrupt_snapshot", "transient_once"] | None = None


class RunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(..., min_length=1, max_length=128)
    session_id: str = Field(..., min_length=1, max_length=128)
    bundle: str = Field(..., min_length=1, max_length=64)
    platform: PlatformType | None = None
    question: str | None = Field(default=None, max_length=2000)
    action: ToolActionType | None = None
    texture: str | None = Field(default=None, max_length=128)
    mode: ModeType = "offline"
    debug: DebugOptions | None = None

    @field_validator("request_id", "session_id", "bundle")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("question")
    @classmethod
    def _normalize_question(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @field_validator("texture")
    @classmethod
    def _normalize_texture(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


class RunAcceptedResponse(BaseModel):
    run_id: str
    request_id: str
    session_id: str
    state: RunStateType
    deduplicated: bool = False


class ErrorDetail(BaseModel):
    code: str
    message: str
    retryable: bool
    request_id: str


class ToolCallRecord(BaseModel):
    tool: str
    args: dict[str, Any]
    duration_ms: float
    cache_hit: bool = False
    retried: bool = False
    item_count: int = 0


class RunEvent(BaseModel):
    run_id: str
    seq: int
    type: EventType
    payload: dict[str, Any]
    timestamp: str


class RunStatusResponse(BaseModel):
    run_id: str
    request_id: str
    session_id: str
    state: RunStateType
    stage: str
    action: OutcomeActionType | None = None
    bundle: str
    bundle_display_name: str | None = None
    platform: PlatformType | None = None
    target_texture: str | None = None
    items: list[str] = Field(default_factory=list)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    scope_note: str = ""
    mode: ModeType = "offline"
    candidates: list[str] = Field(default_factory=list)
    sampling_checklist: list[str] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    timings_ms: dict[str, float] = Field(default_factory=dict)
    error: ErrorDetail | None = None
    created_at: str
    finished_at: str | None = None


class LLMPlanSchema(BaseModel):
    """Strict structured schema required from an external LLM planner.

    The model never outputs items or dependency paths; it only classifies intent
    and extracts validated parameters.
    """

    model_config = ConfigDict(extra="ignore")

    action: Literal["audit", "delta", "impact", "ask_platform", "need_profile"]
    platform: PlatformType | None = None
    texture: str | None = None
    focus_texture: str | None = None
    explanation_hint: str | None = Field(default=None, max_length=300)
