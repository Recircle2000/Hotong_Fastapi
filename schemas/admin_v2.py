from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator


class AdminLoginRequest(BaseModel):
    email: str
    password: str


class AdminLogoutResponse(BaseModel):
    success: bool = True


class AdminSessionUser(BaseModel):
    id: int
    email: str
    is_admin: bool


class AdminSessionResponse(BaseModel):
    authenticated: bool = True
    user: AdminSessionUser


class AdminNoticePayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    content: str = Field(..., min_length=1)
    notice_type: str = Field(default="App")
    is_pinned: bool = False


class AdminNoticeResponse(BaseModel):
    id: int
    title: str
    content: str
    notice_type: str
    is_pinned: bool
    created_at: datetime | None


class AdminNoticeImageResponse(BaseModel):
    url: str
    path: str


class AdminEmergencyNoticePayload(BaseModel):
    category: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1, max_length=255)
    content: str = Field(..., min_length=1)
    created_at: datetime
    end_at: datetime


class AdminEmergencyNoticeResponse(BaseModel):
    id: int
    category: str
    category_label: str
    title: str
    content: str
    created_at: datetime
    end_at: datetime
    status: str


class AdminShuttleStationPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    description: str | None = Field(default=None, max_length=500)
    image_url: str | None = Field(default=None, max_length=500)
    is_active: bool = True


class AdminShuttleStationResponse(BaseModel):
    id: int
    name: str
    latitude: float
    longitude: float
    description: str | None
    image_url: str | None
    is_active: bool


class AdminTaxiLocationPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    category: Literal["campus", "station", "terminal", "other"] = "other"
    sort_order: int = Field(default=0, ge=0, le=10000)
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("location name is empty")
        return normalized


class AdminTaxiLocationResponse(AdminTaxiLocationPayload):
    id: int


class AdminTaxiPartySummaryResponse(BaseModel):
    id: UUID
    departure_location_name: str
    destination_location_name: str
    departure_summary: str
    destination_summary: str | None
    departure_at: datetime
    current_members: int
    max_members: int
    status: str
    cancellation_reason: str | None
    created_at: datetime


class AdminTaxiPartyListResponse(BaseModel):
    items: list[AdminTaxiPartySummaryResponse]
    next_cursor: str | None = None


class AdminShuttleSkipProneStop(BaseModel):
    route_id: int
    station_id: int
    # 적용 시간대(KST, HH:MM)
    start: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


AdminAiAppCheckMode = Literal["off", "monitor", "enforce"]


class AdminAppSettingsResponse(BaseModel):
    taxi_enabled: bool
    taxi_updated_at: datetime | None = None
    shuttle_delay_report_enabled: bool = False
    shuttle_delay_min_reporters: int = 2
    shuttle_skip_prone_stops: list[AdminShuttleSkipProneStop] = []
    weather_enabled: bool = False
    ai_enabled: bool = False
    ai_monthly_budget_krw: int = 12000
    ai_daily_device_limit: int = 30
    ai_app_check_mode: AdminAiAppCheckMode = "monitor"


class AdminAppSettingsUpdateRequest(BaseModel):
    # 들어온 값만 바꾼다. 기존 화면은 taxi_enabled만 보낸다.
    taxi_enabled: bool | None = None
    shuttle_delay_report_enabled: bool | None = None
    shuttle_delay_min_reporters: int | None = Field(default=None, ge=1, le=10)
    shuttle_skip_prone_stops: list[AdminShuttleSkipProneStop] | None = None
    weather_enabled: bool | None = None
    ai_enabled: bool | None = None
    ai_monthly_budget_krw: int | None = Field(default=None, ge=0, le=1000000)
    ai_daily_device_limit: int | None = Field(default=None, ge=1, le=1000)
    ai_app_check_mode: AdminAiAppCheckMode | None = None


class AdminAiModelUsage(BaseModel):
    model: str
    question_count: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_krw: float = 0


class AdminAiHandlingCounts(BaseModel):
    """Decision 2가 읽은 질문을 처리한 방식별 횟수."""

    sentence: int = 0
    light: int = 0
    app: int = 0
    passed: int = 0


class AdminAiUsageResponse(BaseModel):
    year_month: str
    request_count: int = 0
    cache_hit_count: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_krw: int = 0
    monthly_budget_krw: int = 12000
    remaining_budget_krw: int = 12000
    ai_enabled: bool = False
    ai_app_check_mode: AdminAiAppCheckMode = "monitor"
    updated_at: datetime | None = None
    # 이 서버의 Redis에 쌓은 기록이라 위 총계(DB)와 다를 수 있다. Redis를 쓸 수 없으면 null.
    models: list[AdminAiModelUsage] | None = None
    handling: AdminAiHandlingCounts | None = None


class AdminTaxiPartyCancelRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("cancellation reason is empty")
        return normalized


AdminTaxiReportStatus = Literal["pending", "resolved", "dismissed"]


class AdminTaxiReportTargetStats(BaseModel):
    total_reports: int
    distinct_reporters: int


class AdminTaxiReportSummaryResponse(BaseModel):
    id: int
    reason: str
    status: AdminTaxiReportStatus
    created_at: datetime
    reviewed_at: datetime | None
    party_id: UUID | None
    departure_location_name: str | None
    destination_location_name: str | None
    departure_at: datetime | None
    # user_id 대신 해시 앞자리로 만든 익명 ID만 내려준다.
    target_key: str
    target_label: str
    target_stats: AdminTaxiReportTargetStats


class AdminTaxiReportListResponse(BaseModel):
    items: list[AdminTaxiReportSummaryResponse]
    next_cursor: str | None = None


class AdminTaxiReportEvidenceMessage(BaseModel):
    id: int
    type: str
    label: str | None
    content: str
    created_at: datetime
    is_target: bool


AdminTaxiSanctionLevel = Literal["warning", "suspend_3d", "suspend_7d", "permanent"]


class AdminTaxiSanctionResponse(BaseModel):
    id: int
    level: AdminTaxiSanctionLevel
    reason: str
    admin_note: str | None
    starts_at: datetime
    ends_at: datetime | None
    created_at: datetime
    acknowledged_at: datetime | None
    revoked_at: datetime | None
    revoke_reason: str | None
    is_active: bool
    target_key: str
    report_count: int


class AdminTaxiSanctionListResponse(BaseModel):
    items: list[AdminTaxiSanctionResponse]
    next_cursor: str | None = None


class AdminTaxiSanctionCreateRequest(BaseModel):
    level: AdminTaxiSanctionLevel
    reason: str = Field(..., min_length=1, max_length=300)
    admin_note: str | None = Field(default=None, max_length=1000)
    resolve_pending_reports: bool = True

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("sanction reason is empty")
        return normalized

    @field_validator("admin_note")
    @classmethod
    def normalize_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class AdminTaxiSanctionRevokeRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("revoke reason is empty")
        return normalized


class AdminTaxiReportDetailResponse(AdminTaxiReportSummaryResponse):
    detail: str | None
    admin_note: str | None
    reporter_key: str
    reported_message_id: int | None
    departure_summary: str | None
    messages: list[AdminTaxiReportEvidenceMessage]
    evidence_purged: bool
    other_reports: list[AdminTaxiReportSummaryResponse]
    sanction_id: int | None
    target_sanctions: list[AdminTaxiSanctionResponse]
    suggested_level: AdminTaxiSanctionLevel


class AdminTaxiReportUpdateRequest(BaseModel):
    status: AdminTaxiReportStatus
    admin_note: str | None = Field(default=None, max_length=1000)

    @field_validator("admin_note")
    @classmethod
    def normalize_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None
class AdminShuttleTimetableStation(BaseModel):
    station_id: int
    station_name: str
    stop_order: int


class AdminShuttleTimetableRow(BaseModel):
    number: int
    schedule_id: int
    times: list[str]


class AdminShuttleTimetableRoute(BaseModel):
    route_id: int
    route_name: str
    direction: str
    stations: list[AdminShuttleTimetableStation]
    rows: list[AdminShuttleTimetableRow]
    schedule_count: int


class AdminShuttleTimetableSection(BaseModel):
    anchor_id: str
    schedule_type: str
    schedule_type_name: str
    is_active: bool
    is_base_type: bool = False
    routes: list[AdminShuttleTimetableRoute]
    route_count: int
    schedule_count: int


class AdminCityBusRoutePayload(BaseModel):
    # 노선도만 있는 노선은 출발지·종점·시각을 비워 둔다. 게시할 때 시간표에서 빠진다.
    origin: str = Field(default="", max_length=100)
    terminus: str = Field(default="", max_length=100)
    times: list[str] = Field(default_factory=list, max_length=300)


class AdminCityBusRouteCreateRequest(AdminCityBusRoutePayload):
    route_key: str = Field(..., min_length=1, max_length=32)


class AdminCityBusReorderRequest(BaseModel):
    route_keys: list[str]


class AdminCityBusRouteResponse(BaseModel):
    route_key: str
    sort_order: int
    origin: str
    terminus: str
    times: list[str]
    geojson_feature_count: int
    stop_count: int
    updated_at: datetime | None = None


class AdminCityBusPublishRequest(BaseModel):
    # 비우면 즉시 적용, 미래 시각이면 그때부터 앱에 내려간다.
    effective_from: datetime | None = None
    # 앱 설정의 변경이력에 자동 요약과 함께 나가는 한 줄 메모
    note: str | None = Field(default=None, max_length=200)


class AdminCityBusReleaseResponse(BaseModel):
    id: int
    kind: Literal["timetable", "static"]
    version: str
    effective_from: datetime | None = None
    published_at: datetime
    download_url: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    # 지금 앱에 내려가는 게시본
    is_current: bool = False
    # 아직 적용 시각이 오지 않은 예약 게시본
    is_scheduled: bool = False
    note: str | None = None
    # 이전 게시본과 비교한 자동 요약. 비교할 게시본이 없었으면 null
    changes: list[str] | None = None


class AdminCityBusBisTimetableResponse(BaseModel):
    # 아산·천안 BIS 홈페이지에서 받아온 평일 시간표. 비교용이라 DB에는 쓰지 않는다.
    source: Literal["asan", "cheonan"]
    source_url: str
    times: list[str]
    fetched_at: datetime


class AdminCityBusStopRef(BaseModel):
    nodeid: str
    nodeord: int | None = None
    nodenm: str


class AdminCityBusStopRename(AdminCityBusStopRef):
    before: str


class AdminCityBusStopMove(AdminCityBusStopRef):
    meters: int


class AdminCityBusStopsCompareResponse(BaseModel):
    # 공공데이터 경유정류소 목록과 저장된 정류장 JSON의 차이. 비교만 하고 DB에는 쓰지 않는다.
    route_id: str
    city_code: str
    fetched_at: datetime
    current_count: int
    fetched_count: int
    added: list[AdminCityBusStopRef]
    removed: list[AdminCityBusStopRef]
    renamed: list[AdminCityBusStopRename]
    moved: list[AdminCityBusStopMove]
    reordered: bool
    # 교체할 때 PUT /routes/{key}/stops로 그대로 올리는 응답 원문
    fetched: dict[str, Any]


AdminAiGuideCategory = Literal[
    "shuttle_fare",
    "boarding_rules",
    "academic_calendar",
    "shuttle_policy",
    "city_bus_guide",
    "transfer_guide",
    "app_guide",
]


class AdminAiGuidePayload(BaseModel):
    category: AdminAiGuideCategory
    title: str = Field(..., min_length=1, max_length=120)
    keywords: list[str] = Field(default_factory=list, max_length=30)
    content: str = Field(default="", max_length=2000)
    is_active: bool = True
    sort_order: int = Field(default=0, ge=0, le=10000)
    # 노출 기간(KST 날짜, 양 끝 포함). null이면 제한 없음.
    valid_from: date | None = None
    valid_until: date | None = None

    @model_validator(mode="after")
    def check_valid_period(self) -> "AdminAiGuidePayload":
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            raise ValueError("종료일은 시작일과 같거나 늦어야 합니다.")
        return self

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("title is empty")
        return cleaned

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for item in value:
            cleaned = item.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
        return out

    @field_validator("content")
    @classmethod
    def strip_content(cls, value: str) -> str:
        return value.strip()


class AdminAiGuideResponse(AdminAiGuidePayload):
    id: int
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AdminAiGuideMissResponse(BaseModel):
    """등록된 안내가 없어 답하지 못한 검색어."""

    id: int
    query: str
    topic: str | None = None
    count: int
    first_seen_at: datetime
    last_seen_at: datetime


AdminAiErrorReportStatus = Literal["open", "resolved", "dismissed"]


class AdminAiErrorReportResponse(BaseModel):
    id: int
    reason: str
    comment: str | None = None
    user_message: str
    ai_answer: str
    history: list[dict] = Field(default_factory=list)
    steps: list[dict] = Field(default_factory=list)
    cards: list[dict] = Field(default_factory=list)
    campus: str | None = None
    app_version: str | None = None
    platform: str | None = None
    status: AdminAiErrorReportStatus = "open"
    admin_note: str | None = None
    created_at: datetime
    reviewed_at: datetime | None = None


class AdminAiErrorReportUpdatePayload(BaseModel):
    status: AdminAiErrorReportStatus | None = None
    admin_note: str | None = Field(default=None, max_length=1000)

    @field_validator("admin_note")
    @classmethod
    def strip_admin_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None
