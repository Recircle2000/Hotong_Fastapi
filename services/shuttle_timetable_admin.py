"""대시보드 v2 시간표 관리에서 쓰는 일괄 변경(삭제) 로직.

회차를 한 건씩 지우는 기존 API와 달리 한 트랜잭션으로 처리하고 캐시도 한 번만 비운다.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import distinct, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from models.schedule_types import ScheduleException, ScheduleType
from models.shuttle import Schedule, ScheduleStop, ShuttleRoute, ShuttleStation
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


@dataclass
class TimetableRowInput:
    schedule_id: int | None
    times: Sequence[time | None]


def _validate_rows(station_ids: list[int], rows: Sequence[TimetableRowInput]) -> None:
    for row_number, row in enumerate(rows, start=1):
        if len(row.times) != len(station_ids):
            raise TimetableAdminError(
                400, "INVALID_ROW", f"{row_number}번째 행의 칸 수가 정류장 수와 다릅니다."
            )
        filled = [value for value in row.times if value is not None]
        if not filled:
            raise TimetableAdminError(
                400, "EMPTY_ROW", f"{row_number}번째 행에 시각이 하나도 없습니다. 지우려면 행을 삭제하세요."
            )
        # 오타(예: 18:05를 08:05로)를 막는다. 같은 시각이 이어지는 것은 허용한다.
        if any(later < earlier for earlier, later in zip(filled, filled[1:])):
            raise TimetableAdminError(
                400, "TIME_ORDER", f"{row_number}번째 행의 시각이 앞 정류장보다 이릅니다."
            )


def _desired_stops(station_ids: list[int], times: Sequence[time | None]) -> list[tuple[int, time, int]]:
    """(station_id, arrival_time, stop_order). stop_order는 표의 열 순서를 따른다."""
    return [
        (station_id, value, order)
        for order, (station_id, value) in enumerate(zip(station_ids, times), start=1)
        if value is not None
    ]


def _same_stops(schedule: Schedule, desired: list[tuple[int, time, int]]) -> bool:
    """정류장 순서와 시각만 비교한다. 예전 데이터의 stop_order가 1,2,4처럼 띄어 있어도 같은 회차로 본다."""
    current = [
        (stop.station_id, stop.arrival_time)
        for stop in sorted(schedule.stops, key=lambda item: (item.stop_order, item.id))
    ]
    return current == [(station_id, value) for station_id, value, _ in desired]


def _ensure_fits_table(station_ids: list[int], schedules: Sequence[Schedule]) -> None:
    """남길 회차가 "정류장 하나 = 열 하나, 열 순서대로 정차" 모양인지 확인한다.

    순환 노선처럼 한 회차가 같은 정류장을 두 번 지나거나 회차마다 정류장 순서가 다르면,
    조회 화면이 한 열로 합쳐 보여 주므로 그대로 저장하면 시각이 사라지거나 순서가 바뀐다.
    """
    position = {station_id: index for index, station_id in enumerate(station_ids)}
    for schedule in schedules:
        sequence = [
            stop.station_id
            for stop in sorted(schedule.stops, key=lambda item: (item.stop_order, item.id))
        ]
        columns = [position[station_id] for station_id in sequence if station_id in position]
        if len(set(sequence)) != len(sequence) or columns != sorted(columns):
            raise TimetableAdminError(
                400,
                "UNSUPPORTED_TIMETABLE",
                "이 노선 시간표는 같은 정류장을 두 번 지나거나 회차마다 정류장 순서가 달라 표 편집으로 저장할 수 없습니다. "
                "CSV로 내보내 고친 뒤 다시 등록하세요.",
            )


def save_route_timetable(
    db: Session,
    schedule_type: str,
    route_id: int,
    station_ids: list[int],
    rows: Sequence[TimetableRowInput],
    base_schedule_ids: Sequence[int],
) -> dict:
    """편집한 노선 표 하나를 저장한다.

    기존 회차는 ID를 유지한 채 바뀐 것만 고치고(지연 제보의 운행 상태 기록이 남는다),
    새 행은 회차로 만들고, 표에서 빠진 회차는 지운다. 한 트랜잭션으로 처리한다.
    """
    if db.get(ShuttleRoute, route_id) is None:
        raise TimetableAdminError(404, "ROUTE_NOT_FOUND", f"노선 {route_id}을(를) 찾을 수 없습니다.")

    # 두 관리자가 동시에 저장하면 같은 스냅샷으로 검증을 통과해 정류장 행이 섞일 수 있어 회차 행을 잠근다.
    # (SQLite 테스트에서는 무시된다.)
    existing = (
        db.query(Schedule)
        .filter(Schedule.schedule_type == schedule_type, Schedule.route_id == route_id)
        .with_for_update()
        .all()
    )
    type_exists = (
        db.query(ScheduleType.id).filter(ScheduleType.schedule_type == schedule_type).first()
        is not None
    )
    if not type_exists and not existing:
        raise TimetableAdminError(
            404, "SCHEDULE_TYPE_NOT_FOUND", f"일정 유형 '{schedule_type}'을 찾을 수 없습니다."
        )

    if len(set(station_ids)) != len(station_ids):
        raise TimetableAdminError(400, "DUPLICATE_STATION", "같은 정류장이 두 열에 있습니다.")
    found_station_ids = {
        station_id
        for (station_id,) in db.query(ShuttleStation.id).filter(ShuttleStation.id.in_(station_ids))
    }
    missing_stations = [station_id for station_id in station_ids if station_id not in found_station_ids]
    if missing_stations:
        raise TimetableAdminError(
            404, "STATION_NOT_FOUND", f"정류장 {missing_stations[0]}을(를) 찾을 수 없습니다."
        )

    _validate_rows(station_ids, rows)

    existing_by_id = {schedule.id: schedule for schedule in existing}
    if set(existing_by_id) != set(base_schedule_ids):
        raise TimetableAdminError(
            409,
            "STALE_TIMETABLE",
            "편집하는 동안 이 시간표가 다른 곳에서 바뀌었습니다. 새로고침한 뒤 다시 편집하세요.",
        )

    requested_ids = [row.schedule_id for row in rows if row.schedule_id is not None]
    if len(set(requested_ids)) != len(requested_ids):
        raise TimetableAdminError(400, "DUPLICATE_SCHEDULE", "같은 회차가 두 행에 있습니다.")
    unknown_ids = [schedule_id for schedule_id in requested_ids if schedule_id not in existing_by_id]
    if unknown_ids:
        raise TimetableAdminError(
            400,
            "SCHEDULE_MISMATCH",
            f"회차 {unknown_ids[0]}은(는) 이 노선·유형의 회차가 아닙니다.",
        )

    _ensure_fits_table(station_ids, [existing_by_id[schedule_id] for schedule_id in requested_ids])

    created = updated = unchanged = 0
    delete_ids = [schedule_id for schedule_id in existing_by_id if schedule_id not in set(requested_ids)]

    try:
        _delete_schedules(db, delete_ids)

        for row in rows:
            desired = _desired_stops(station_ids, row.times)
            start_time, end_time = desired[0][1], desired[-1][1]

            if row.schedule_id is None:
                schedule = Schedule(
                    route_id=route_id,
                    schedule_type=schedule_type,
                    start_time=start_time,
                    end_time=end_time,
                )
                db.add(schedule)
                db.flush()
                created += 1
            else:
                schedule = existing_by_id[row.schedule_id]
                if (
                    _same_stops(schedule, desired)
                    and schedule.start_time == start_time
                    and schedule.end_time == end_time
                ):
                    unchanged += 1
                    continue
                schedule.start_time = start_time
                schedule.end_time = end_time
                db.query(ScheduleStop).filter(ScheduleStop.schedule_id == schedule.id).delete(
                    synchronize_session=False
                )
                updated += 1

            for station_id, arrival_time, stop_order in desired:
                db.add(
                    ScheduleStop(
                        schedule_id=schedule.id,
                        station_id=station_id,
                        arrival_time=arrival_time,
                        stop_order=stop_order,
                    )
                )
        db.commit()
    except Exception:
        db.rollback()
        raise

    if created or updated or delete_ids:
        invalidate_timetable_caches()

    return {
        "schedule_type": schedule_type,
        "route_id": route_id,
        "created_count": created,
        "updated_count": updated,
        "deleted_count": len(delete_ids),
        "unchanged_count": unchanged,
    }


def list_schedule_type_summaries(db: Session) -> list[dict]:
    """일정 유형 화면 목록. 유형마다 회차·노선·예외 수를 붙인다."""
    schedule_counts = {
        code: (schedule_count, route_count)
        for code, schedule_count, route_count in db.query(
            Schedule.schedule_type,
            func.count(Schedule.id),
            func.count(distinct(Schedule.route_id)),
        ).group_by(Schedule.schedule_type)
    }
    exception_counts = dict(
        db.query(ScheduleException.schedule_type, func.count(ScheduleException.id)).group_by(
            ScheduleException.schedule_type
        )
    )
    summaries = []
    for record in db.query(ScheduleType).order_by(ScheduleType.id):
        schedule_count, route_count = schedule_counts.get(record.schedule_type, (0, 0))
        summaries.append(
            {
                "schedule_type": record.schedule_type,
                "schedule_type_name": record.schedule_type_name,
                "is_active": bool(record.is_activate),
                "is_base_type": is_base_schedule_type(record.schedule_type),
                "schedule_count": schedule_count,
                "route_count": route_count,
                "exception_count": exception_counts.get(record.schedule_type, 0),
            }
        )
    return summaries


def copy_schedule_type_timetable(
    db: Session,
    source_type: str,
    target_type: str,
    target_name: str | None = None,
    target_is_active: bool = True,
) -> dict:
    """한 유형의 시간표 전체를 다른 유형으로 복사한다.

    새 학기·방학 시간표를 기존 시간표에서 시작해 일부만 고치는 용도다.
    대상 유형이 없으면 만들고, 이미 회차가 있으면 섞이지 않도록 막는다.
    """
    if source_type == target_type:
        raise TimetableAdminError(400, "SAME_TYPE", "복사할 유형과 대상 유형이 같습니다.")

    source_schedules = (
        db.query(Schedule)
        .options(selectinload(Schedule.stops))
        .filter(Schedule.schedule_type == source_type)
        .order_by(Schedule.route_id, Schedule.start_time, Schedule.id)
        .all()
    )
    if not source_schedules:
        raise TimetableAdminError(404, "TIMETABLE_EMPTY", "복사할 시간표가 없습니다.")

    target = db.query(ScheduleType).filter(ScheduleType.schedule_type == target_type).first()
    created_type = target is None
    if target is None:
        name = (target_name or "").strip()
        if not name:
            raise TimetableAdminError(400, "TARGET_NAME_REQUIRED", "새 유형의 이름을 입력하세요.")
        if db.query(ScheduleType.id).filter(ScheduleType.schedule_type_name == name).first():
            raise TimetableAdminError(409, "DUPLICATE_TYPE_NAME", f"'{name}' 이름의 유형이 이미 있습니다.")
    else:
        existing = db.query(Schedule.id).filter(Schedule.schedule_type == target_type).count()
        if existing:
            raise TimetableAdminError(
                409,
                "TARGET_NOT_EMPTY",
                f"'{target.schedule_type_name}' 유형에 이미 회차 {existing}개가 있습니다. 먼저 시간표를 비우세요.",
            )

    try:
        if created_type:
            db.add(
                ScheduleType(
                    schedule_type=target_type,
                    schedule_type_name=name,
                    is_activate=target_is_active,
                )
            )
        for source in source_schedules:
            copy = Schedule(
                route_id=source.route_id,
                schedule_type=target_type,
                start_time=source.start_time,
                end_time=source.end_time,
            )
            db.add(copy)
            db.flush()
            for stop in source.stops:
                db.add(
                    ScheduleStop(
                        schedule_id=copy.id,
                        station_id=stop.station_id,
                        arrival_time=stop.arrival_time,
                        stop_order=stop.stop_order,
                    )
                )
        db.commit()
    except IntegrityError as error:
        # 같은 코드·이름으로 두 요청이 동시에 들어와 사전 검사를 둘 다 통과한 경우.
        db.rollback()
        raise TimetableAdminError(
            409, "DUPLICATE_SCHEDULE_TYPE", "같은 코드나 이름의 유형이 방금 만들어졌습니다. 새로고침 후 다시 시도하세요."
        ) from error
    except Exception:
        db.rollback()
        raise

    invalidate_timetable_caches(schedule_types_changed=created_type)
    return {
        "source_schedule_type": source_type,
        "target_schedule_type": target_type,
        "created_type": created_type,
        "copied_schedule_count": len(source_schedules),
    }


def build_schedule_type_calendar(db: Session, start: date, days: int) -> list[dict]:
    """날짜마다 앱에 어떤 유형 시간표가 나가는지 미리 본다.

    앱과 같은 resolve_schedule_type을 쓴다. 적용 유형에 회차가 없거나 유형이 꺼져 있으면
    그날 앱 시간표가 비므로 따로 표시한다.
    """
    from fastapi import HTTPException

    from routers.shuttle import resolve_schedule_type
    from services.holiday import is_holiday

    types_with_timetable = {
        code for (code,) in db.query(Schedule.schedule_type).distinct()
    }
    calendar = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        entry = {
            "date": day,
            "is_holiday": is_holiday(db, day),
            "schedule_type": None,
            "schedule_type_name": None,
            "is_base_type": False,
            "has_timetable": False,
            "problem": None,
        }
        try:
            code, name = resolve_schedule_type(db, day)
        except HTTPException:
            entry["problem"] = "적용할 유형이 비활성화되어 앱에 시간표가 나가지 않습니다."
        else:
            entry.update(
                schedule_type=code,
                schedule_type_name=name,
                is_base_type=is_base_schedule_type(code),
                has_timetable=code in types_with_timetable,
            )
            if not entry["has_timetable"]:
                entry["problem"] = f"'{name}' 유형에 회차가 없어 앱 시간표가 비어 있습니다."
        calendar.append(entry)
    return calendar
