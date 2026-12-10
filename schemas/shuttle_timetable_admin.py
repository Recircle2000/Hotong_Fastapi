from datetime import time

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
