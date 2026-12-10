from datetime import date, time

from pydantic import BaseModel, Field


class AdminTimetableClearResponse(BaseModel):
    schedule_type: str
    route_id: int | None = None
    deleted_schedule_count: int


class AdminScheduleTypeDeletePreview(BaseModel):
    schedule_type: str
    schedule_type_name: str
    is_active: bool
    # 요일·공휴일 기본 유형이면 유형 삭제는 막고 시간표 비우기만 허용한다.
    is_base_type: bool
    applied_today: bool
    route_count: int
    schedule_count: int
    # 지연 제보 화면에서 관리자가 확정한 회차 운행 상태. 회차와 함께 사라진다.
    run_override_count: int
    exception_count: int
    # 지난 것과 꺼진 것은 past로 센다. active·upcoming은 앱에 실제로 적용되는(켜진) 예외만이다.
    past_exception_count: int
    active_exception_count: int
    upcoming_exception_count: int


class AdminScheduleTypeDeleteResponse(BaseModel):
    schedule_type: str
    deleted_schedule_count: int
    deleted_exception_count: int


class AdminTimetableRowInput(BaseModel):
    # 기존 회차면 ID, 새로 추가한 행이면 null.
    schedule_id: int | None = None
    # station_ids와 같은 순서·길이. 그 정류장에 서지 않으면 null.
    times: list[time | None]


class AdminTimetableSaveRequest(BaseModel):
    # 표의 열(정류장) 순서. 칸의 stop_order는 이 순서를 따른다.
    station_ids: list[int] = Field(min_length=1, max_length=80)
    rows: list[AdminTimetableRowInput] = Field(max_length=500)
    # 편집을 시작할 때 화면에 있던 회차 ID. 그 사이 다른 곳에서 회차가 늘거나 지워졌으면 409로 막는다.
    base_schedule_ids: list[int] = Field(default_factory=list)


class AdminTimetableSaveResponse(BaseModel):
    schedule_type: str
    route_id: int
    created_count: int
    updated_count: int
    deleted_count: int
    unchanged_count: int



class AdminScheduleTypeSummary(BaseModel):
    schedule_type: str
    schedule_type_name: str
    is_active: bool
    is_base_type: bool
    schedule_count: int
    route_count: int
    exception_count: int


class AdminScheduleTypeCopyRequest(BaseModel):
    # schedules.schedule_type 컬럼이 20자라 그 안으로 맞춘다.
    target_schedule_type: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_-]+$")
    # 대상 유형이 없을 때 새로 만들 이름. 이미 있는 유형이면 무시한다.
    target_schedule_type_name: str | None = Field(default=None, max_length=50)
    target_is_active: bool = True


class AdminScheduleTypeCopyResponse(BaseModel):
    source_schedule_type: str
    target_schedule_type: str
    created_type: bool
    copied_schedule_count: int


class AdminScheduleCalendarDay(BaseModel):
    date: date
    is_holiday: bool
    schedule_type: str | None
    schedule_type_name: str | None
    is_base_type: bool
    # 적용 유형에 회차가 있는지. 없으면 그날 앱 시간표가 빈다.
    has_timetable: bool
    problem: str | None
