from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


ShuttleDelayReportType = Literal["ARRIVED", "NOT_YET", "PASSED_BY"]
ShuttleDelayReportMode = Literal["WAITING", "RIDING"]
ShuttleRunDelayStatus = Literal["cancelled", "suspected_cancelled", "delayed", "not_yet", "skipped"]


class ShuttleDelayReportRequest(BaseModel):
    route_id: int
    station_id: int
    # 앱에서 열어 둔 회차·정류장. 서버가 회차를 맞출 때 동점 처리용 힌트로만 쓴다.
    stop_order_hint: int | None = None
    hint_schedule_id: int | None = None
    report_type: ShuttleDelayReportType
    mode: ShuttleDelayReportMode


class ShuttleStopDelay(BaseModel):
    stop_order: int
    delay_minutes: int


class ShuttleNotYetStop(BaseModel):
    stop_order: int
    count: int
    as_of: datetime
    # 만차로 직행했을 수 있는 정류장·시간대의 제보
    skip_possible: bool = False


class ShuttleNotYet(BaseModel):
    # 회차 전체 기준(서로 다른 기기 수, 마지막 제보 시각)
    count: int
    as_of: datetime
    # 정류장별 내역. 정류장 S의 제보는 S와 그 뒤 정류장에만 해당한다.
    stops: list[ShuttleNotYetStop] = []


class ShuttleSkippedStop(BaseModel):
    stop_order: int
    count: int
    confirmed: bool


class ShuttleRunDelay(BaseModel):
    schedule_id: int
    route_id: int
    status: ShuttleRunDelayStatus
    # 대표 지연(분). 음수는 일찍 지나간 것. 도착 관측이 없으면 null
    delay_minutes: int | None = None
    as_of: datetime | None = None
    confirmed: bool = False
    reporter_count: int = 0
    stop_delays: list[ShuttleStopDelay] = []
    not_yet: ShuttleNotYet | None = None
    cancel_reporter_count: int = 0
    skipped_stops: list[ShuttleSkippedStop] = []
    # 만차로 직행했을 수 있는 정류장에서 미도착 제보가 있음
    skip_possible: bool = False


class ShuttleDelayReportResponse(BaseModel):
    matched_schedule_id: int | None = None
    ambiguous: bool = False
    item: ShuttleRunDelay | None = None
    server_time: datetime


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
