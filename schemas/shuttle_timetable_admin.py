from pydantic import BaseModel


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
