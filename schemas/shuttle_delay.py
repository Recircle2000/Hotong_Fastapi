from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator


ShuttleDelayReportType = Literal["ARRIVED", "NOT_YET", "PASSED_BY"]
ShuttleDelayReportMode = Literal["WAITING", "RIDING"]
# 관리자 화면은 계산한 상태를 모두 본다.
ShuttleRunDelayStatus = Literal["cancelled", "suspected_cancelled", "delayed", "not_yet", "skipped"]
# 앱에는 회차를 헷갈릴 일이 없는 상태만 보낸다. 미도착·만차 직행은 정류장 실시간(stops)으로 보낸다.
ShuttlePublicRunStatus = Literal["cancelled", "suspected_cancelled", "delayed"]

MAX_ROUTES_PER_REPORT = 6


class ShuttleDelayReportRequest(BaseModel):
    # "안 와요"는 그 정류장에서 기다리는 여정 노선 모두에 한 번에 낸다.
    route_ids: list[int] = Field(default_factory=list)
    # 예전 개발 빌드 호환용. route_ids로 합친다.
    route_id: int | None = None
    station_id: int
    # 회차 힌트는 예전 빌드 호환용으로만 받는다. 새 앱은 보내지 않는다.
    stop_order_hint: int | None = None
    hint_schedule_id: int | None = None
    report_type: ShuttleDelayReportType
    mode: ShuttleDelayReportMode
    # "n분째 안 와요"의 기다린 시간(분)
    waited_minutes: int | None = Field(default=None, ge=0, le=60)
    # 버스는 왔지만 만차라 못 탐
    full: bool = False
    # 앱에서 누른 뒤 보내기까지 걸린 시간(초). 위치 확인·재전송으로 늦어져도 누른 시각으로 기록한다.
    elapsed_seconds: int = Field(default=0, ge=0)
    # 앱이 누를 때 만든 ID. 같은 ID로 다시 보내면 한 번만 저장하고, 취소 단위가 된다.
    client_report_id: str | None = Field(default=None, max_length=36)

    @model_validator(mode="after")
    def _merge_route_ids(self):
        merged = list(dict.fromkeys([*self.route_ids, *([self.route_id] if self.route_id is not None else [])]))
        if not merged:
            raise ValueError("route_ids is required")
        if len(merged) > MAX_ROUTES_PER_REPORT:
            raise ValueError(f"route_ids allows at most {MAX_ROUTES_PER_REPORT} routes")
        self.route_ids = merged
        return self


class ShuttleStopDelay(BaseModel):
    stop_order: int
    delay_minutes: int


class ShuttleSkippedStop(BaseModel):
    stop_order: int
    count: int
    confirmed: bool


class ShuttleRunDelay(BaseModel):
    schedule_id: int
    route_id: int
    status: ShuttlePublicRunStatus
    # 대표 지연(분). 음수는 일찍 지나간 것. 도착 관측이 없으면 null
    delay_minutes: int | None = None
    as_of: datetime | None = None
    confirmed: bool = False
    reporter_count: int = 0
    stop_delays: list[ShuttleStopDelay] = []
    cancel_reporter_count: int = 0


class ShuttleDelayReportResponse(BaseModel):
    client_report_id: str
    report_ids: list[int]
    # 실제로 저장한 노선. 그 시간대에 이 정류장을 지나는 회차가 없는 노선은 빠진다.
    route_ids: list[int]
    server_time: datetime


# --- 정류장 실시간 -----------------------------------------------------------
class ShuttleStopBus(BaseModel):
    # 정류장에 버스가 온 시각(같은 버스로 묶은 제보 중 가장 이른 것)
    at: datetime
    reporters: int
    # 탑승자 제보가 있음
    rider: bool = False
    # 만차라 못 탔다는 제보가 있음
    full: bool = False


class ShuttleStopNotYet(BaseModel):
    # 이 시각부터 버스가 안 왔다
    since: datetime
    count: int
    as_of: datetime


class ShuttleStopApproaching(BaseModel):
    # 앞 정류장에서 본 버스와 이 정류장 도착 예상
    from_station_id: int
    seen_at: datetime
    eta: datetime
    reporters: int
    rider: bool = False
    full: bool = False


class ShuttleStopPassedEstimate(BaseModel):
    # 뒤 정류장(from_station_id)에서 seen_at에 본 버스로 짐작한, 이 정류장을 지난 시각
    at: datetime
    from_station_id: int
    seen_at: datetime
    reporters: int
    rider: bool = False


class ShuttleStopUpstreamNotYet(BaseModel):
    # 가장 가까운 앞 정류장의 "안 와요". 도착 예상은 만들지 않는다.
    station_id: int
    since: datetime
    count: int
    as_of: datetime
    # 앞 정류장에서 이 정류장까지 시간표 소요(분)
    travel_minutes: int = 0


class ShuttleStopSkipped(BaseModel):
    # 만차로 이 정류장에 안 서고 지나갔다는 탑승자 제보
    at: datetime
    count: int


class ShuttleStopLive(BaseModel):
    route_id: int
    station_id: int
    last_bus: ShuttleStopBus | None = None
    passed_estimate: ShuttleStopPassedEstimate | None = None
    not_yet: ShuttleStopNotYet | None = None
    approaching: ShuttleStopApproaching | None = None
    upstream_not_yet: ShuttleStopUpstreamNotYet | None = None
    skipped: ShuttleStopSkipped | None = None
    # 지금이 만차 직행이 잦은 시간대
    skip_possible: bool = False


class ShuttleSkipProneStop(BaseModel):
    route_id: int
    station_id: int
    start: str
    end: str


class ShuttleDelaysResponse(BaseModel):
    date: date
    enabled: bool
    server_time: datetime
    items: list[ShuttleRunDelay]
    skip_prone_stops: list[ShuttleSkipProneStop] = []
    stops: list[ShuttleStopLive] = []


# --- 관리자 ---------------------------------------------------------------
class AdminShuttleDelayReportItem(BaseModel):
    id: int
    route_id: int
    route_name: str
    station_id: int
    station_name: str
    report_type: ShuttleDelayReportType
    mode: ShuttleDelayReportMode
    observed_at: datetime
    hint_schedule_id: int | None = None
    matched_schedule_id: int | None = None
    matched_start_time: str | None = None
    ambiguous: bool = False
    delay_minutes: int | None = None
    waited_minutes: int | None = None
    is_full: bool = False
    is_hidden: bool
    device_id: int
    device_label: str
    device_blocked: bool


class AdminShuttleDelayReportListResponse(BaseModel):
    items: list[AdminShuttleDelayReportItem]
    next_cursor: str | None = None


class AdminShuttleDelayReportUpdateRequest(BaseModel):
    is_hidden: bool


class AdminShuttleDeviceBlockRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


class AdminShuttleRunItem(BaseModel):
    schedule_id: int
    route_id: int
    route_name: str
    start_time: str
    end_time: str
    status: ShuttleRunDelayStatus | None = None
    delay_minutes: int | None = None
    confirmed: bool = False
    reporter_count: int = 0
    not_yet_count: int = 0
    cancel_reporter_count: int = 0
    skipped_stops: list[ShuttleSkippedStop] = []
    override_status: Literal["CANCELLED", "NORMAL"] | None = None
    override_note: str | None = None


class AdminShuttleRunOverrideRequest(BaseModel):
    date: date
    status: Literal["CANCELLED", "NORMAL"] | None = None
    note: str | None = Field(default=None, max_length=500)
