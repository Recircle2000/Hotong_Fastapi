from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AiHistoryMessage(BaseModel):
    """이전 대화 히스토리 1건 (텍스트만 수용, 도구 JSON 미전송)."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    text: str = Field(..., min_length=1, max_length=300)

    @field_validator("text")
    @classmethod
    def strip_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("history message text is empty")
        return cleaned


class AiChatRequest(BaseModel):
    """POST /api/ai/chat 요청 스키마.

    위치정보법 준수를 위해 extra="forbid"로 위치 좌표(location/latitude/longitude) 등
    정의되지 않은 필드를 원천 차단한다.
    """

    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=300)
    history: list[AiHistoryMessage] = Field(default_factory=list, max_length=8)
    campus: Literal["아산", "천안"] = "아산"
    recent_context: str | None = Field(default=None, max_length=320)
    install_id: str | None = Field(default=None, max_length=128)
    include_debug: bool = False

    @field_validator("message")
    @classmethod
    def strip_message(cls, value: str) -> str:
        # 연속 공백이 길면 시각 파서 정규식이 느려지므로 하나로 줄이되,
        # 선택 조건 구분자("\n(조건)")를 위한 줄바꿈은 유지한다.
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", value).strip()
        cleaned = re.sub(r" *\n *", "\n", cleaned)
        cleaned = re.sub(r"\n{2,}", "\n", cleaned)
        if not cleaned:
            raise ValueError("message is empty")
        return cleaned

    @field_validator("recent_context")
    @classmethod
    def strip_recent_context(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split()).strip()
        return cleaned or None

    @field_validator("install_id")
    @classmethod
    def strip_install_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class AiSuggestionPayload(BaseModel):
    label: str
    prompt: str


class AiClarificationPayload(BaseModel):
    question: str
    suggestions: list[AiSuggestionPayload] = Field(default_factory=list)
    switch_label: str | None = None
    alternate: AiClarificationPayload | None = None


AiClarificationPayload.model_rebuild()


class AiUsagePayload(BaseModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_krw: float = 0.0
    cache_hit: bool = False
    model: str = ""


class AiThoughtStepPayload(BaseModel):
    id: str
    label: str
    status: Literal["done", "failed"] = "done"
    detail: str | None = None
    elapsed_ms: int | None = None
    is_tool: bool = False
    debug_input: str | None = None
    debug_output: str | None = None
    usage: AiUsagePayload | None = None


class AiQuotaPayload(BaseModel):
    daily_limit: int
    daily_used: int
    daily_remaining: int


class AiChatResponse(BaseModel):
    text: str
    cards: list[dict[str, Any]] = Field(default_factory=list)
    clarification: AiClarificationPayload | None = None
    steps: list[AiThoughtStepPayload] = Field(default_factory=list)
    usage: AiUsagePayload = Field(default_factory=AiUsagePayload)
    quota: AiQuotaPayload | None = None


AiErrorReportReason = Literal[
    "wrong_timetable",
    "misunderstood",
    "wrong_guide",
    "other",
]


class AiErrorReportStepPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64)
    label: str = Field(..., min_length=1, max_length=120)
    status: Literal["running", "done", "failed"] = "done"
    detail: str | None = Field(default=None, max_length=200)
    elapsed_ms: int | None = Field(default=None, ge=0, le=600_000)
    is_tool: bool = False


class AiErrorReportCardPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(..., min_length=1, max_length=40)
    title: str = Field(..., min_length=1, max_length=120)
    subtitle: str | None = Field(default=None, max_length=160)


class AiErrorReportRequest(BaseModel):
    """POST /api/ai/report 요청 스키마.

    사용자 동의(`consent=True`) 하에 오류 제보에 필요한 대화·생각과정만 수용하며,
    `extra="forbid"`로 위치 좌표나 불필요한 개인정보 필드를 차단한다.
    """

    model_config = ConfigDict(extra="forbid")

    consent: Literal[True]
    reason: AiErrorReportReason
    comment: str | None = Field(default=None, max_length=500)
    user_message: str = Field(..., min_length=1, max_length=500)
    ai_answer: str = Field(..., min_length=1, max_length=2000)
    history: list[AiHistoryMessage] = Field(default_factory=list, max_length=6)
    steps: list[AiErrorReportStepPayload] = Field(default_factory=list, max_length=20)
    cards: list[AiErrorReportCardPayload] = Field(default_factory=list, max_length=8)
    campus: Literal["아산", "천안"] | None = None
    app_version: str | None = Field(default=None, max_length=40)
    platform: Literal["ios", "android", "other"] | None = None
    install_id: str | None = Field(default=None, max_length=128)

    @field_validator("comment", "app_version", "install_id")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("user_message", "ai_answer")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text is empty")
        return cleaned


class AiErrorReportResponse(BaseModel):
    id: int
    status: str
    created_at: datetime
    fallback_hint: Literal["none", "on_device"] = "none"
