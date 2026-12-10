from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from database import get_db
from models import User
from routers.admin_v2 import get_admin_api_user
from schemas.shuttle_timetable_admin import (
    AdminScheduleTypeDeletePreview,
    AdminScheduleTypeDeleteResponse,
    AdminTimetableClearResponse,
    AdminTimetableSaveRequest,
    AdminTimetableSaveResponse,
)
from services.shuttle_timetable_admin import (
    TimetableAdminError,
    TimetableRowInput,
    build_schedule_type_delete_preview,
    clear_schedule_type_timetable,
    delete_schedule_type_completely,
    save_route_timetable,
)

# 조회(GET /api/admin-v2/shuttle-timetable)는 routers/admin_v2.py에 있다.
router = APIRouter(prefix="/api/admin-v2", tags=["Admin V2 Shuttle Timetable"])


def _raise(exc: TimetableAdminError) -> None:
    raise HTTPException(
        status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
    ) from exc


@router.put(
    "/shuttle-timetable/{schedule_type}/routes/{route_id}",
    response_model=AdminTimetableSaveResponse,
)
def save_admin_route_timetable(
    schedule_type: str,
    route_id: int,
    payload: AdminTimetableSaveRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    """시간표 관리 화면에서 편집한 노선 표 하나를 통째로 저장한다."""
    del current_admin
    try:
        return save_route_timetable(
            db,
            schedule_type,
            route_id,
            station_ids=payload.station_ids,
            rows=[TimetableRowInput(row.schedule_id, row.times) for row in payload.rows],
            base_schedule_ids=payload.base_schedule_ids,
        )
    except TimetableAdminError as exc:
        _raise(exc)


@router.delete(
    "/shuttle-timetable/{schedule_type}",
    response_model=AdminTimetableClearResponse,
)
def clear_admin_timetable(
    schedule_type: str,
    route_id: int | None = Query(default=None),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    """유형의 시간표(route_id를 주면 그 노선만)를 비운다. 유형과 예외는 남는다."""
    del current_admin
    try:
        deleted = clear_schedule_type_timetable(db, schedule_type, route_id)
    except TimetableAdminError as exc:
        _raise(exc)
    return AdminTimetableClearResponse(
        schedule_type=schedule_type,
        route_id=route_id,
        deleted_schedule_count=deleted,
    )


@router.get(
    "/shuttle-schedule-types/{schedule_type}/delete-preview",
    response_model=AdminScheduleTypeDeletePreview,
)
def preview_admin_schedule_type_delete(
    schedule_type: str,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        return build_schedule_type_delete_preview(db, schedule_type)
    except TimetableAdminError as exc:
        _raise(exc)


@router.delete(
    "/shuttle-schedule-types/{schedule_type}",
    response_model=AdminScheduleTypeDeleteResponse,
)
def delete_admin_schedule_type(
    schedule_type: str,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    """유형과 그 유형의 회차·예외를 함께 지운다. 요일·공휴일 기본 유형은 거부한다."""
    del current_admin
    try:
        return delete_schedule_type_completely(db, schedule_type)
    except TimetableAdminError as exc:
        _raise(exc)
