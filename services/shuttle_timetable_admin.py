"""대시보드 v2 시간표 관리에서 쓰는 일괄 변경(삭제) 로직.

회차를 한 건씩 지우는 기존 API와 달리 한 트랜잭션으로 처리하고 캐시도 한 번만 비운다.
"""

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from models.schedule_types import ScheduleException, ScheduleType
from models.shuttle import Schedule, ScheduleStop
from models.shuttle_delay import ShuttleDelayReport, ShuttleRunOverride
from utils.redis_client import delete_pattern

KST = ZoneInfo("Asia/Seoul")

# 요일·공휴일로 기본 적용되는 유형. routers/shuttle.py의 resolve_schedule_type이 코드로 고정해 쓰므로
# 유형 자체를 지우면 그 요일에 앱 시간표가 비어 버린다. 시간표 비우기까지만 허용한다.
BASE_SCHEDULE_TYPES = ("Weekday", "Weekday_friday", "Saturday", "Holiday")


class TimetableAdminError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass
class ExceptionCounts:
    past: int = 0
    active: int = 0
    upcoming: int = 0


def kst_today() -> date:
    return datetime.now(KST).date()


def is_base_schedule_type(schedule_type: str) -> bool:
    return schedule_type in BASE_SCHEDULE_TYPES


def invalidate_timetable_caches(*, schedule_types_changed: bool = False) -> None:
    """회차·유형·예외가 바뀐 뒤 앱이 보는 셔틀 캐시를 비운다."""
    from routers.shuttle import invalidate_date_resolution_cache
    from services.shuttle_delay import invalidate_shuttle_delay_cache

    delete_pattern("schedules:*")
    delete_pattern("schedule_stops:*")
    delete_pattern("station_route_memberships:*")
    delete_pattern("route_stations:*")
    # 날짜별 시간표·여정 캐시도 여기서 같이 지운다.
    invalidate_date_resolution_cache()
    invalidate_shuttle_delay_cache()
    if schedule_types_changed:
        delete_pattern("schedule_types")
        delete_pattern("schedule_exceptions")


def _delete_schedules(db: Session, schedule_ids: list[int]) -> None:
    """회차와 딸린 행을 지운다. DB의 ON DELETE에 기대지 않고 직접 정리해 SQLite 테스트에서도 같게 동작한다."""
    if not schedule_ids:
        return
    db.query(ScheduleStop).filter(ScheduleStop.schedule_id.in_(schedule_ids)).delete(
        synchronize_session=False
    )
    db.query(ShuttleRunOverride).filter(
        ShuttleRunOverride.schedule_id.in_(schedule_ids)
    ).delete(synchronize_session=False)
    db.query(ShuttleDelayReport).filter(
        ShuttleDelayReport.hint_schedule_id.in_(schedule_ids)
    ).update({ShuttleDelayReport.hint_schedule_id: None}, synchronize_session=False)
    db.query(Schedule).filter(Schedule.id.in_(schedule_ids)).delete(
        synchronize_session=False
    )


def _schedule_ids(db: Session, schedule_type: str, route_id: int | None = None) -> list[int]:
    query = db.query(Schedule.id).filter(Schedule.schedule_type == schedule_type)
    if route_id is not None:
        query = query.filter(Schedule.route_id == route_id)
    return [schedule_id for (schedule_id,) in query.all()]


def clear_schedule_type_timetable(
    db: Session, schedule_type: str, route_id: int | None = None
) -> int:
    """유형(필요하면 노선 하나)의 회차를 모두 지운다. 유형과 예외는 남긴다."""
    schedule_ids = _schedule_ids(db, schedule_type, route_id)
    if not schedule_ids:
        raise TimetableAdminError(404, "TIMETABLE_EMPTY", "삭제할 시간표가 없습니다.")

    try:
        _delete_schedules(db, schedule_ids)
        db.commit()
    except Exception:
        db.rollback()
        raise

    invalidate_timetable_caches()
    return len(schedule_ids)


def _get_schedule_type(db: Session, schedule_type: str) -> ScheduleType:
    record = (
        db.query(ScheduleType).filter(ScheduleType.schedule_type == schedule_type).first()
    )
    if record is None:
        raise TimetableAdminError(
            404, "SCHEDULE_TYPE_NOT_FOUND", f"일정 유형 '{schedule_type}'을 찾을 수 없습니다."
        )
    return record


def _exception_counts(db: Session, schedule_type: str, today: date) -> ExceptionCounts:
    counts = ExceptionCounts()
    exceptions = (
        db.query(ScheduleException)
        .filter(ScheduleException.schedule_type == schedule_type)
        .all()
    )
    for exception in exceptions:
        # 꺼진 예외는 앱 시간표에 영향이 없으므로 "적용 중·예정" 경고에 세지 않는다.
        if exception.end_date < today or not exception.is_activate:
            counts.past += 1
        elif exception.start_date > today:
            counts.upcoming += 1
        else:
            counts.active += 1
    return counts


def _applied_today(db: Session, schedule_type: str, today: date) -> bool:
    from fastapi import HTTPException

    from routers.shuttle import resolve_schedule_type

    try:
        applied_type, _ = resolve_schedule_type(db, today)
    except HTTPException:
        return False
    return applied_type == schedule_type


def build_schedule_type_delete_preview(db: Session, schedule_type: str) -> dict:
    """유형을 통째로 지우기 전에 무엇이 함께 사라지는지 알려 준다."""
    record = _get_schedule_type(db, schedule_type)
    today = kst_today()
    schedule_ids = _schedule_ids(db, schedule_type)
    route_count = (
        db.query(Schedule.route_id)
        .filter(Schedule.schedule_type == schedule_type)
        .distinct()
        .count()
    )
    run_override_count = 0
    if schedule_ids:
        run_override_count = (
            db.query(ShuttleRunOverride)
            .filter(ShuttleRunOverride.schedule_id.in_(schedule_ids))
            .count()
        )
    exceptions = _exception_counts(db, schedule_type, today)

    return {
        "schedule_type": record.schedule_type,
        "schedule_type_name": record.schedule_type_name,
        "is_active": bool(record.is_activate),
        "is_base_type": is_base_schedule_type(schedule_type),
        "applied_today": _applied_today(db, schedule_type, today),
        "route_count": route_count,
        "schedule_count": len(schedule_ids),
        "run_override_count": run_override_count,
        "exception_count": exceptions.past + exceptions.active + exceptions.upcoming,
        "past_exception_count": exceptions.past,
        "active_exception_count": exceptions.active,
        "upcoming_exception_count": exceptions.upcoming,
    }


def delete_schedule_type_completely(db: Session, schedule_type: str) -> dict:
    """유형과 그 유형의 회차·예외를 한 트랜잭션으로 지운다. 기본 유형은 막는다."""
    record = _get_schedule_type(db, schedule_type)
    if is_base_schedule_type(schedule_type):
        raise TimetableAdminError(
            400,
            "BASE_SCHEDULE_TYPE",
            "요일·공휴일 기본 유형은 삭제할 수 없습니다. 시간표 비우기나 비활성화를 사용하세요.",
        )

    schedule_ids = _schedule_ids(db, schedule_type)
    exception_count = (
        db.query(ScheduleException)
        .filter(ScheduleException.schedule_type == schedule_type)
        .count()
    )

    try:
        _delete_schedules(db, schedule_ids)
        db.query(ScheduleException).filter(
            ScheduleException.schedule_type == schedule_type
        ).delete(synchronize_session=False)
        db.delete(record)
        db.commit()
    except Exception:
        db.rollback()
        raise

    invalidate_timetable_caches(schedule_types_changed=True)
    return {
        "schedule_type": schedule_type,
        "deleted_schedule_count": len(schedule_ids),
        "deleted_exception_count": exception_count,
    }
