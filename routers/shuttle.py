from collections import defaultdict
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
import logging
import re
from sqlalchemy import and_, func
from sqlalchemy.orm import Session, aliased
from sqlalchemy.exc import OperationalError, ProgrammingError
from typing import List
from datetime import time, date
from utils.security import get_current_admin

from database import get_db
from models.shuttle import Schedule, ScheduleStop, ShuttleStation, ShuttleRoute
from models.schedule_types import ScheduleType, ScheduleException
from utils.redis_client import get_cache, set_cache, delete_pattern
from utils.serializer import serialize_models
from services.holiday import is_holiday
from schemas.shuttle_delay import (
    ShuttleDelayReportRequest,
    ShuttleDelayReportResponse,
    ShuttleDelaysResponse,
)
from services.shuttle_delay import ShuttleDelayError, get_delays_for_date, submit_report, withdraw_report
from schemas.shuttle import (
    JourneyDestinationResponse,
    JourneySearchResponse,
    RouteResponse,
    RouteStationResponse,
    ScheduleCreate,
    ScheduleExceptionCreate,
    ScheduleExceptionResponse,
    ScheduleExceptionUpdate,
    ScheduleResponse,
    ScheduleStopResponse,
    ScheduleTypeByDateResponse,
    ScheduleTypeCreate,
    ScheduleTypeResponse,
    ScheduleTypeUpdate,
    ScheduleUpdate,
    StationResponse,
    StationRouteMembershipResponse,
    StationScheduleResponse,
    StationSchedulesByDateResponse,
)

router = APIRouter()
logger = logging.getLogger(__name__)
RESOLVED_SCHEDULE_TYPE_CACHE_KEY_PREFIX = "resolved_schedule_type"
STATION_ROUTE_MEMBERSHIPS_CACHE_KEY = "station_route_memberships:active"
JOURNEY_CACHE_KEY_PREFIX = "shuttle_journeys:v8"
JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX = "shuttle_journey_destinations:v6"
STATION_DIRECTION_SUFFIX_PATTERN = re.compile(
    r"\s*[\[(]\s*(?:천캠|아캠|천안|아산)방향\s*[\])]\s*$"
)
STATION_LOGICAL_NAME_ALIASES = {
    "아산캠퍼스 [출발]": "아산캠퍼스",
    "아산캠퍼스 [도착]": "아산캠퍼스",
    "천안캠퍼스 [출발]": "천안캠퍼스",
    "천안캠퍼스 [도착]": "천안캠퍼스",
    "천안 충무병원": "천안 충무병원",
    "천안 충무병원 맞은편": "천안 충무병원",
}
CAMPUS_STATION_NAMES = {"아산캠퍼스", "천안캠퍼스"}


def invalidate_date_resolution_cache() -> None:
    """날짜마다 적용 일정이 달라지는 캐시를 지운다. 예외 일정이나 공휴일이 바뀌면 부른다."""
    delete_pattern(f"{RESOLVED_SCHEDULE_TYPE_CACHE_KEY_PREFIX}:*")
    delete_pattern("schedules-by-date:*")
    # 정류장별 날짜 시간표(station_schedules:{id}:{date})도 날짜 판단 결과에 따라 달라진다.
    delete_pattern("station_schedules:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")


def _is_missing_relation_or_column(exc: ProgrammingError | OperationalError, *names: str) -> bool:
    message = str(getattr(exc, "orig", exc)).lower()
    return any(name.lower() in message for name in names)

# 캐시 get/set 공통화 헬퍼 함수
def get_or_set_cache(key: str, db_query_func, serializer):
    cached = get_cache(key)
    if cached is not None:
        return cached
    data = db_query_func()
    if not data:
        raise HTTPException(status_code=404, detail="데이터 없음")
    serialized = serializer(data)
    set_cache(key, serialized)
    return serialized

# schedule_type 결정 유틸 함수
def resolve_schedule_type(db: Session, target_date: date) -> tuple[str, str]:
    cache_key = f"{RESOLVED_SCHEDULE_TYPE_CACHE_KEY_PREFIX}:{target_date.isoformat()}"
    cached_data = get_cache(cache_key)
    if isinstance(cached_data, dict):
        cached_schedule_type = cached_data.get("schedule_type")
        cached_schedule_type_name = cached_data.get("schedule_type_name")
        if cached_schedule_type and cached_schedule_type_name:
            return cached_schedule_type, cached_schedule_type_name

    weekday = target_date.weekday()  # 0=월요일, 6=일요일
    # 1. 기본 타입 결정
    if weekday == 5:
        base_schedule_type = "Saturday"
    elif weekday == 4:
        base_schedule_type = "Weekday_friday"
    elif weekday == 6:
        base_schedule_type = "Holiday"
    else:
        base_schedule_type = "Weekday"
    # 2. 공휴일 판단
    holiday = is_holiday(db, target_date)
    if holiday:
        base_schedule_type = "Holiday"
    # 3. 예외 일정 매칭
    try:
        schedule_exceptions = db.query(ScheduleException, ScheduleType).join(
            ScheduleType,
            ScheduleException.schedule_type == ScheduleType.schedule_type
        ).filter(
            ScheduleException.start_date <= target_date,
            ScheduleException.end_date >= target_date,
            ScheduleException.is_activate.is_(True),
            ScheduleType.is_activate.is_(True)
        ).all()
    except (ProgrammingError, OperationalError) as exc:
        db.rollback()
        if _is_missing_relation_or_column(exc, "schedule_exceptions", "include_weekday_friday"):
            logger.warning(
                "Schedule exception schema is unavailable. Falling back to base schedule type resolution."
            )
            schedule_exceptions = []
        else:
            raise
    applicable_exception = None
    applicable_exception_type = None
    if schedule_exceptions:
        # 겹치는 예외는 기간이 짧은 것, 같으면 나중에 만든 것이 먼저다.
        # 방학 같은 긴 예외 위에 하루짜리 예외를 얹으면 그날은 하루짜리가 적용된다.
        schedule_exceptions = sorted(
            schedule_exceptions,
            key=lambda pair: ((pair[0].end_date - pair[0].start_date).days, -pair[0].id),
        )
        for exception, exception_type in schedule_exceptions:
            should_apply_exception = False
            # 월~금 공휴일은 요일 칸이 아니라 '공휴일' 칸을 본다.
            # 예전에는 금요일 공휴일이 '금요일' 칸을 봐서 방학 중 성탄절에 방학 운행이 나왔다.
            # 토·일은 공휴일이어도 그 요일 칸을 본다(토·일 전용 예외가 공휴일과 겹쳐도 적용되도록).
            if weekday == 5:
                should_apply_exception = exception.include_saturday
            elif weekday == 6:
                should_apply_exception = exception.include_sunday
            elif holiday:
                should_apply_exception = exception.include_holiday
            elif weekday == 4:
                should_apply_exception = exception.include_weekday_friday
            else:
                should_apply_exception = exception.include_weekday
            if should_apply_exception:
                applicable_exception = exception
                applicable_exception_type = exception_type
                break
    if applicable_exception:
        result = {
            "schedule_type": applicable_exception.schedule_type,
            "schedule_type_name": applicable_exception_type.schedule_type_name
        }
        set_cache(cache_key, result)
        return result["schedule_type"], result["schedule_type_name"]
    else:
        schedule_type = base_schedule_type
    # 4. 활성화 여부 확인 및 이름 반환
    try:
        schedule_type_info = db.query(ScheduleType).filter(
            ScheduleType.schedule_type == schedule_type,
            ScheduleType.is_activate.is_(True)
        ).first()
    except (ProgrammingError, OperationalError) as exc:
        db.rollback()
        if _is_missing_relation_or_column(exc, "schedule_types"):
            raise HTTPException(
                status_code=503,
                detail="schedule_types schema is missing. Run `alembic upgrade head`."
            ) from exc
        raise
    if not schedule_type_info:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule type '{schedule_type}' is not active for date {target_date}"
        )
    result = {
        "schedule_type": schedule_type,
        "schedule_type_name": schedule_type_info.schedule_type_name
    }
    set_cache(cache_key, result)
    return result["schedule_type"], result["schedule_type_name"]


def _get_active_station(db: Session, station_id: int) -> ShuttleStation:
    station = db.query(ShuttleStation).filter(
        ShuttleStation.id == station_id,
        ShuttleStation.is_active.is_(True),
    ).first()
    if station is None:
        raise HTTPException(
            status_code=404,
            detail=f"Active station with id {station_id} not found",
        )
    return station


def _fill_intermediate_stop_counts(db: Session, journeys_by_schedule: dict) -> None:
    """출발과 도착 사이에 실제로 서는 정류장 수를 센다.

    stop_order는 시간표 표의 열 번호로 매겨져 그 회차가 서지 않는 열(빈 칸)만큼 번호가 건너뛴다.
    그래서 번호 차이로 세면 서지 않는 정류장까지 경유로 잡힌다.
    """
    if not journeys_by_schedule:
        return
    stop_orders = db.query(ScheduleStop.schedule_id, ScheduleStop.stop_order).filter(
        ScheduleStop.schedule_id.in_(list(journeys_by_schedule))
    ).all()
    for schedule_id, stop_order in stop_orders:
        journey = journeys_by_schedule[schedule_id]
        if journey["origin_stop_order"] < stop_order < journey["destination_stop_order"]:
            journey["intermediate_stop_count"] += 1


def _duration_minutes(origin_time: time, destination_time: time) -> int:
    origin_seconds = (
        origin_time.hour * 3600 + origin_time.minute * 60 + origin_time.second
    )
    destination_seconds = (
        destination_time.hour * 3600
        + destination_time.minute * 60
        + destination_time.second
    )
    difference = destination_seconds - origin_seconds
    if difference < 0:
        difference += 24 * 60 * 60
    return difference // 60


def _directional_station_base_name(name: str) -> str | None:
    stripped_name = name.strip()
    aliased_name = STATION_LOGICAL_NAME_ALIASES.get(stripped_name)
    if aliased_name is not None:
        return aliased_name
    base_name = STATION_DIRECTION_SUFFIX_PATTERN.sub("", stripped_name).strip()
    return base_name if base_name != stripped_name else None


def _logical_station_group(
    db: Session,
    station: ShuttleStation,
) -> tuple[str, list[int]]:
    base_name = _directional_station_base_name(station.name)
    if base_name is None:
        return station.name, [station.id]

    candidates = db.query(ShuttleStation).filter(
        ShuttleStation.is_active.is_(True),
        ShuttleStation.name.contains(base_name),
    ).all()
    station_ids = sorted(
        candidate.id
        for candidate in candidates
        if _directional_station_base_name(candidate.name) == base_name
    )
    return base_name, station_ids or [station.id]


@router.get(
    "/journey-destinations",
    response_model=List[JourneyDestinationResponse],
)
def get_journey_destinations(
    origin_station_id: int,
    date: date,
    db: Session = Depends(get_db),
):
    """선택한 날짜에 출발 정류장 이후로 이동 가능한 정류장을 반환합니다."""
    origin_station = _get_active_station(db, origin_station_id)
    origin_station_name, origin_station_ids = _logical_station_group(
        db,
        origin_station,
    )
    cache_key = (
        f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:"
        f"{origin_station_id}:{date.isoformat()}"
    )
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data

    schedule_type, _ = resolve_schedule_type(db, date)
    origin_stop = aliased(ScheduleStop)
    destination_stop = aliased(ScheduleStop)

    destinations = db.query(
        ShuttleStation.id.label("station_id"),
        ShuttleStation.name.label("station_name"),
    ).join(
        destination_stop,
        destination_stop.station_id == ShuttleStation.id,
    ).join(
        Schedule,
        destination_stop.schedule_id == Schedule.id,
    ).join(
        origin_stop,
        and_(
            origin_stop.schedule_id == Schedule.id,
            origin_stop.station_id.in_(origin_station_ids),
        ),
    ).filter(
        Schedule.schedule_type == schedule_type,
        destination_stop.stop_order > origin_stop.stop_order,
        ShuttleStation.is_active.is_(True),
    ).distinct().order_by(
        ShuttleStation.name,
        ShuttleStation.id,
    ).all()

    result = [
        {
            "station_id": destination.station_id,
            "station_name": destination.station_name,
        }
        for destination in destinations
    ]
    grouped_destinations = {}
    for destination in result:
        base_name = _directional_station_base_name(destination["station_name"])
        group_key = base_name or f"station:{destination['station_id']}"
        grouped_destination = grouped_destinations.get(group_key)
        if (
            grouped_destination is None
            or destination["station_id"] < grouped_destination["station_id"]
        ):
            grouped_destinations[group_key] = {
                "station_id": destination["station_id"],
                "station_name": base_name or destination["station_name"],
            }
    result = sorted(
        grouped_destinations.values(),
        key=lambda destination: (
            destination["station_name"],
            destination["station_id"],
        ),
    )
    if origin_station_name not in CAMPUS_STATION_NAMES:
        result = [
            destination
            for destination in result
            if destination["station_name"] in CAMPUS_STATION_NAMES
        ]
    set_cache(cache_key, result)
    return result


@router.get("/journeys", response_model=JourneySearchResponse)
def get_journeys(
    origin_station_id: int,
    destination_station_id: int,
    date: date,
    db: Session = Depends(get_db),
):
    """출발지와 도착지를 같은 회차에서 순서대로 경유하는 직행 여정을 조회합니다."""
    if origin_station_id == destination_station_id:
        raise HTTPException(
            status_code=400,
            detail="Origin and destination stations must be different",
        )

    origin_station = _get_active_station(db, origin_station_id)
    destination_station = _get_active_station(db, destination_station_id)
    origin_station_name, origin_station_ids = _logical_station_group(
        db,
        origin_station,
    )
    destination_station_name, destination_station_ids = _logical_station_group(
        db,
        destination_station,
    )
    if (
        origin_station_name not in CAMPUS_STATION_NAMES
        and destination_station_name not in CAMPUS_STATION_NAMES
    ):
        raise HTTPException(
            status_code=400,
            detail="Intermediate stops can only be used for campus-bound journeys",
        )
    cache_key = (
        f"{JOURNEY_CACHE_KEY_PREFIX}:{origin_station_id}:"
        f"{destination_station_id}:{date.isoformat()}"
    )
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data

    schedule_type, schedule_type_name = resolve_schedule_type(db, date)
    if set(origin_station_ids).intersection(destination_station_ids):
        raise HTTPException(
            status_code=400,
            detail="Origin and destination stations must be different",
        )
    origin_stop = aliased(ScheduleStop)
    destination_stop = aliased(ScheduleStop)

    rows = db.query(
        Schedule.id.label("schedule_id"),
        Schedule.route_id,
        ShuttleRoute.route_name,
        origin_stop.station_id.label("origin_station_id"),
        origin_stop.arrival_time.label("origin_arrival_time"),
        destination_stop.arrival_time.label("destination_arrival_time"),
        origin_stop.stop_order.label("origin_stop_order"),
        destination_stop.stop_order.label("destination_stop_order"),
    ).join(
        ShuttleRoute,
        Schedule.route_id == ShuttleRoute.id,
    ).join(
        origin_stop,
        and_(
            origin_stop.schedule_id == Schedule.id,
            origin_stop.station_id.in_(origin_station_ids),
        ),
    ).join(
        destination_stop,
        and_(
            destination_stop.schedule_id == Schedule.id,
            destination_stop.station_id.in_(destination_station_ids),
        ),
    ).filter(
        Schedule.schedule_type == schedule_type,
        origin_stop.stop_order < destination_stop.stop_order,
    ).order_by(
        origin_stop.arrival_time,
        Schedule.id,
    ).all()

    journeys_by_schedule = {}
    for row in rows:
        journey = {
            "schedule_id": row.schedule_id,
            "route_id": row.route_id,
            "route_name": row.route_name,
            "origin_station_id": row.origin_station_id,
            "origin_arrival_time": row.origin_arrival_time,
            "destination_arrival_time": row.destination_arrival_time,
            "origin_stop_order": row.origin_stop_order,
            "destination_stop_order": row.destination_stop_order,
            "duration_minutes": _duration_minutes(
                row.origin_arrival_time,
                row.destination_arrival_time,
            ),
            # 실제 정차 수로 아래에서 다시 센다. stop_order는 CSV 열 번호라 빈 칸이 있으면 건너뛴다.
            "intermediate_stop_count": 0,
        }
        existing = journeys_by_schedule.get(row.schedule_id)
        if (
            existing is None
            or journey["destination_stop_order"]
            < existing["destination_stop_order"]
        ):
            journeys_by_schedule[row.schedule_id] = journey
    _fill_intermediate_stop_counts(db, journeys_by_schedule)
    journeys = sorted(
        journeys_by_schedule.values(),
        key=lambda journey: (
            journey["origin_arrival_time"],
            journey["schedule_id"],
        ),
    )
    result = {
        "schedule_type": schedule_type,
        "schedule_type_name": schedule_type_name,
        "date": date.isoformat(),
        "origin_station_id": origin_station.id,
        "origin_station_name": origin_station_name,
        "destination_station_id": destination_station.id,
        "destination_station_name": destination_station_name,
        "journeys": journeys,
    }
    set_cache(cache_key, result)
    return result

@router.get("/schedules", response_model=List[ScheduleResponse])
def get_schedules(
    route_id: int,
    schedule_type: str,
    db: Session = Depends(get_db)
):
    """
    특정 노선 ID와 일정 유형에 따른 셔틀 일정을 조회합니다.
    """
    cache_key = f"schedules:{route_id}:{schedule_type}"
    return get_or_set_cache(
        cache_key,
        lambda: db.query(Schedule).filter(
            Schedule.route_id == route_id,
            Schedule.schedule_type == schedule_type
        ).all(),
        serialize_models
    )

@router.get("/schedules-by-date")
def get_schedules_by_date(
    route_id: int,
    date: date,
    db: Session = Depends(get_db)
):
    """
    특정 노선 ID와 날짜에 따른 셔틀 일정을 조회합니다.
    요일, 공휴일, 예외 일정을 모두 고려하여 해당 날짜에 적용되는 일정을 반환합니다.
    """
    cache_key = f"schedules-by-date:{route_id}:{date}"
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data
    # schedule_type 결정 (유틸 함수 사용)
    schedule_type, schedule_type_name = resolve_schedule_type(db, date)
    schedules = db.query(Schedule).filter(
        Schedule.route_id == route_id,
        Schedule.schedule_type == schedule_type
    ).all()
    if not schedules:
        raise HTTPException(
            status_code=404,
            detail=f"No schedules found for route {route_id} on {date} (type: {schedule_type})"
        )
    result = {
        "schedule_type": schedule_type,
        "schedule_type_name": schedule_type_name,
        "date": date.isoformat(),
        "schedules": serialize_models(schedules)
    }
    set_cache(cache_key, result)
    return result

@router.get("/schedule-type-by-date", response_model=ScheduleTypeByDateResponse)
def get_schedule_type_by_date(
    date: date,
    db: Session = Depends(get_db)
):
    """
    주어진 날짜에 적용되는 셔틀 일정 유형을 조회합니다.
    """
    _, schedule_type_name = resolve_schedule_type(db, date)
    return {"schedule_type_name": schedule_type_name}

@router.get("/schedules/{schedule_id}/stops", response_model=List[ScheduleStopResponse])
def get_schedule_stops(
    schedule_id: int,
    db: Session = Depends(get_db)
):
    """
    특정 일정 ID에 대한 모든 정류장 정보를 조회합니다.
    """
    # Redis 캐시 키 생성
    cache_key = f"schedule_stops:{schedule_id}"
    
    # Redis 캐시 확인
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data
    
    # 캐시가 없는 경우 DB에서 조회
    stops = db.query(
        ShuttleStation.id.label('station_id'),
        ScheduleStop.arrival_time,
        ScheduleStop.stop_order,
        ShuttleStation.name.label('station_name')
    ).join(
        ShuttleStation,
        ScheduleStop.station_id == ShuttleStation.id
    ).filter(
        ScheduleStop.schedule_id == schedule_id
    ).order_by(
        ScheduleStop.stop_order
    ).all()

    if not stops:
        raise HTTPException(
            status_code=404,
            detail=f"No stops found for schedule {schedule_id}"
        )
    
    # SQLAlchemy Result 객체를 사전 리스트로 변환
    result = [
        {
            "station_id": stop.station_id,
            "arrival_time": stop.arrival_time.isoformat() if hasattr(stop.arrival_time, 'isoformat') else stop.arrival_time,
            "stop_order": stop.stop_order,
            "station_name": stop.station_name
        } for stop in stops
    ]
    
    # Redis에 응답 데이터 캐싱
    set_cache(cache_key, result)
    
    return result

@router.get("/stations/{station_id}/schedules", response_model=List[StationScheduleResponse])
def get_station_schedules(
    station_id: int,
    db: Session = Depends(get_db)
):
    """
    특정 정류장 ID에 대한 모든 셔틀 일정을 조회합니다.
    """
    cache_key = f"station_schedules:{station_id}"
    def db_query():
        return db.query(
            Schedule.id.label('schedule_id'),
            Schedule.route_id,
            ShuttleStation.name.label('station_name'),
            ScheduleStop.arrival_time,
            ScheduleStop.stop_order,
            Schedule.schedule_type
        ).join(
            ScheduleStop, Schedule.id == ScheduleStop.schedule_id
        ).join(
            ShuttleStation, ScheduleStop.station_id == ShuttleStation.id
        ).filter(
            ScheduleStop.station_id == station_id
        ).order_by(
            Schedule.route_id,
            Schedule.start_time,
            ScheduleStop.stop_order
        ).all()
    def serializer(schedules):
        if not schedules:
            return []
        return [
            {
                "schedule_id": schedule.schedule_id,
                "route_id": schedule.route_id,
                "station_name": schedule.station_name,
                "arrival_time": schedule.arrival_time.isoformat() if hasattr(schedule.arrival_time, 'isoformat') else schedule.arrival_time,
                "stop_order": schedule.stop_order,
                "schedule_type": schedule.schedule_type
            } for schedule in schedules
        ]
    return get_or_set_cache(cache_key, db_query, serializer)

@router.get("/stations", response_model=List[StationResponse])
def get_stations(
        station_id: int | None = None,
        db: Session = Depends(get_db)
):
    """
    모든 셔틀 정류장 목록을 조회합니다.
    station_id가 제공되면 해당 정류장만 조회합니다.
    """
    cache_key = f"stations:active:{station_id if station_id else 'all'}"
    def db_query():
        query = db.query(ShuttleStation).filter(ShuttleStation.is_active.is_(True))
        if station_id:
            station = query.filter(
                ShuttleStation.id == station_id
            ).first()
            if not station:
                return []
            return [station]
        return query.all()
    return get_or_set_cache(cache_key, db_query, serialize_models)

@router.get("/stations/route-memberships", response_model=List[StationRouteMembershipResponse])
def get_station_route_memberships(db: Session = Depends(get_db)):
    """
    활성 정류장별 연결된 셔틀 노선 ID 목록을 조회합니다.
    """
    cached_data = get_cache(STATION_ROUTE_MEMBERSHIPS_CACHE_KEY)
    if cached_data is not None:
        return cached_data

    station_route_pairs = db.query(
        ScheduleStop.station_id.label("station_id"),
        Schedule.route_id.label("route_id"),
    ).join(
        Schedule, ScheduleStop.schedule_id == Schedule.id
    ).join(
        ShuttleStation, ScheduleStop.station_id == ShuttleStation.id
    ).filter(
        ShuttleStation.is_active.is_(True)
    ).distinct().order_by(
        ScheduleStop.station_id,
        Schedule.route_id,
    ).all()

    memberships: dict[int, set[int]] = defaultdict(set)
    for pair in station_route_pairs:
        memberships[pair.station_id].add(pair.route_id)

    result = [
        {
            "station_id": station_id,
            "route_ids": sorted(route_ids),
        }
        for station_id, route_ids in sorted(memberships.items())
    ]
    set_cache(STATION_ROUTE_MEMBERSHIPS_CACHE_KEY, result)
    return result

@router.get("/routes/{route_id}/stations", response_model=List[RouteStationResponse])
def get_route_stations(
    route_id: int,
    db: Session = Depends(get_db)
):
    """
    가장 많은 활성 정류장을 지나는 회차를 기준으로 노선 정류장을 순서대로 조회합니다.
    """
    cache_key = f"route_stations:{route_id}:all"
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data

    route = db.query(ShuttleRoute.id).filter(ShuttleRoute.id == route_id).first()
    if not route:
        raise HTTPException(status_code=404, detail=f"Route with id {route_id} not found")

    stop_count = func.count(ScheduleStop.station_id).label("stop_count")
    reference_schedule = db.query(
        Schedule.id.label("schedule_id"),
        stop_count,
    ).join(
        ScheduleStop,
        Schedule.id == ScheduleStop.schedule_id,
    ).join(
        ShuttleStation,
        ScheduleStop.station_id == ShuttleStation.id,
    ).filter(
        Schedule.route_id == route_id,
        ShuttleStation.is_active.is_(True),
    ).group_by(
        Schedule.id,
        Schedule.start_time,
    ).order_by(
        stop_count.desc(),
        Schedule.start_time,
        Schedule.id,
    ).first()

    if not reference_schedule:
        result = []
        set_cache(cache_key, result, expire=None)
        return result

    stops = db.query(
        ScheduleStop.stop_order,
        ShuttleStation.id.label("station_id"),
        ShuttleStation.name.label("station_name"),
    ).join(
        ShuttleStation,
        ScheduleStop.station_id == ShuttleStation.id,
    ).filter(
        ScheduleStop.schedule_id == reference_schedule.schedule_id,
        ShuttleStation.is_active.is_(True),
    ).order_by(
        ScheduleStop.stop_order,
        ShuttleStation.id,
    ).all()

    result = [
        {
            "stop_order": stop.stop_order,
            "station_id": stop.station_id,
            "station_name": stop.station_name,
        }
        for stop in stops
    ]
    set_cache(cache_key, result, expire=None)
    return result

@router.get("/routes", response_model=List[RouteResponse])
def get_routes(
    route_id: int | None = None,
    db: Session = Depends(get_db)
):
    """
    모든 셔틀 노선 목록을 조회합니다.
    route_id가 제공되면 해당 노선만 조회합니다.
    """
    cache_key = f"routes:{route_id if route_id else 'all'}"
    def db_query():
        if route_id:
            route = db.query(ShuttleRoute).filter(
                ShuttleRoute.id == route_id
            ).first()
            if not route:
                return []
            return [route]
        else:
            return db.query(ShuttleRoute).all()
    return get_or_set_cache(cache_key, db_query, serialize_models)

@router.get("/schedule-types", response_model=List[ScheduleTypeResponse])
def get_schedule_types(db: Session = Depends(get_db)):
    """
    모든 일정 유형(평일, 주말, 공휴일 등) 목록을 조회합니다.
    """
    cache_key = "schedule_types"
    return get_or_set_cache(cache_key, lambda: db.query(ScheduleType).all(), serialize_models)

@router.post("/admin/schedule-types", response_model=ScheduleTypeResponse)
def create_schedule_type(
    schedule_type_data: ScheduleTypeCreate,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    새로운 일정 유형을 생성합니다. (관리자 권한 필요)
    """
    # 이미 존재하는지 확인
    existing = db.query(ScheduleType).filter(
        ScheduleType.schedule_type == schedule_type_data.schedule_type
    ).first()
    
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"일정 유형 코드 '{schedule_type_data.schedule_type}'가 이미 존재합니다."
        )
    
    # 이름도 중복 확인
    existing_name = db.query(ScheduleType).filter(
        ScheduleType.schedule_type_name == schedule_type_data.schedule_type_name
    ).first()
    
    if existing_name:
        raise HTTPException(
            status_code=400,
            detail=f"일정 유형 이름 '{schedule_type_data.schedule_type_name}'이 이미 존재합니다."
        )
    
    # 새 일정 유형 생성
    new_schedule_type = ScheduleType(**schedule_type_data.dict())
    db.add(new_schedule_type)
    
    try:
        db.commit()
        db.refresh(new_schedule_type)
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, 
            detail=f"일정 유형 생성 중 오류가 발생했습니다: {str(e)}"
        )
    
    # 캐시 무효화
    delete_pattern("schedule_types")
    delete_pattern(f"{RESOLVED_SCHEDULE_TYPE_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")
    
    return new_schedule_type

@router.put("/admin/schedule-types/{schedule_type}", response_model=ScheduleTypeResponse)
def update_schedule_type(
    schedule_type: str,
    schedule_type_data: ScheduleTypeUpdate,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    기존 일정 유형을 수정합니다. (관리자 권한 필요)
    """
    # 일정 유형 존재 확인
    db_schedule_type = db.query(ScheduleType).filter(
        ScheduleType.schedule_type == schedule_type
    ).first()
    
    if not db_schedule_type:
        raise HTTPException(
            status_code=404,
            detail=f"일정 유형 '{schedule_type}'을 찾을 수 없습니다."
        )
    
    # 이름 중복 확인 (이름이 변경된 경우)
    if schedule_type_data.schedule_type_name and schedule_type_data.schedule_type_name != db_schedule_type.schedule_type_name:
        existing_name = db.query(ScheduleType).filter(
            ScheduleType.schedule_type_name == schedule_type_data.schedule_type_name
        ).first()
        
        if existing_name:
            raise HTTPException(
                status_code=400,
                detail=f"일정 유형 이름 '{schedule_type_data.schedule_type_name}'이 이미 존재합니다."
            )
    
    # 업데이트할 데이터 설정
    if schedule_type_data.schedule_type_name:
        db_schedule_type.schedule_type_name = schedule_type_data.schedule_type_name
    if schedule_type_data.is_activate is not None:
        db_schedule_type.is_activate = schedule_type_data.is_activate
    
    try:
        db.commit()
        db.refresh(db_schedule_type)
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, 
            detail=f"일정 유형 업데이트 중 오류가 발생했습니다: {str(e)}"
        )
    
    # 캐시 무효화
    delete_pattern("schedule_types")
    delete_pattern("schedules-by-date:*")
    delete_pattern("schedule_exceptions")
    delete_pattern(f"{RESOLVED_SCHEDULE_TYPE_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")
    
    return db_schedule_type

@router.delete("/admin/schedule-types/{schedule_type}")
def delete_schedule_type(
    schedule_type: str,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    일정 유형을 삭제합니다. (관리자 권한 필요)
    해당 유형을 사용하는 일정이나 예외가 있으면 삭제할 수 없습니다.
    """
    # 일정 유형 존재 확인
    db_schedule_type = db.query(ScheduleType).filter(
        ScheduleType.schedule_type == schedule_type
    ).first()
    
    if not db_schedule_type:
        raise HTTPException(
            status_code=404,
            detail=f"일정 유형 '{schedule_type}'을 찾을 수 없습니다."
        )
    
    # 관련 일정 있는지 확인
    schedules = db.query(Schedule).filter(
        Schedule.schedule_type == schedule_type
    ).count()
    
    if schedules > 0:
        raise HTTPException(
            status_code=400,
            detail=f"이 일정 유형을 사용하는 {schedules}개의 일정이 있어 삭제할 수 없습니다. 대신 비활성화하세요."
        )
    
    # 예외 일정 있는지 확인
    exceptions = db.query(ScheduleException).filter(
        ScheduleException.schedule_type == schedule_type
    ).count()
    
    if exceptions > 0:
        raise HTTPException(
            status_code=400,
            detail=f"이 일정 유형을 사용하는 {exceptions}개의 예외 일정이 있어 삭제할 수 없습니다. 먼저 예외 일정을 삭제하세요."
        )
    
    # 삭제 진행
    try:
        db.delete(db_schedule_type)
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, 
            detail=f"일정 유형 삭제 중 오류가 발생했습니다: {str(e)}"
        )
    
    # 캐시 무효화
    delete_pattern("schedule_types")
    delete_pattern(f"{RESOLVED_SCHEDULE_TYPE_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")
    
    return {"message": f"일정 유형 '{schedule_type}'이 삭제되었습니다."}

# 관리자 API 엔드포인트 추가
@router.post("/admin/schedules", status_code=201)
def create_schedule(
    schedule_data: ScheduleCreate,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    새로운 셔틀 일정을 생성합니다. (관리자 권한 필요)
    """
    # 1. 해당 route가 존재하는지 확인
    route = db.query(ShuttleRoute).filter(ShuttleRoute.id == schedule_data.route_id).first()
    if not route:
        raise HTTPException(status_code=404, detail=f"Route with id {schedule_data.route_id} not found")
    
    # 2. 스케줄 객체 생성
    new_schedule = Schedule(
        route_id=schedule_data.route_id,
        schedule_type=schedule_data.schedule_type,
        start_time=schedule_data.start_time,
        end_time=schedule_data.end_time
    )
    db.add(new_schedule)
    db.flush()  # ID 할당을 위해 flush

    requested_station_ids = {stop.station_id for stop in schedule_data.stops}
    existing_station_ids = set()
    if requested_station_ids:
        existing_station_ids = {
            station_id for (station_id,) in db.query(ShuttleStation.id).filter(
                ShuttleStation.id.in_(requested_station_ids)
            ).all()
        }
    
    # 3. 스케줄 정류장 객체 생성
    for stop_data in schedule_data.stops:
        if stop_data.station_id not in existing_station_ids:
            db.rollback()
            raise HTTPException(status_code=404, detail=f"Station with id {stop_data.station_id} not found")
        
        new_stop = ScheduleStop(
            schedule_id=new_schedule.id,
            station_id=stop_data.station_id,
            arrival_time=stop_data.arrival_time,
            stop_order=stop_data.stop_order
        )
        db.add(new_stop)
    
    # 4. 커밋
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to create schedule: {str(e)}")
    
    # 5. 캐시 무효화
    delete_pattern(f"schedules:*")
    delete_pattern(f"schedules-by-date:*")
    delete_pattern("station_schedules:*")
    delete_pattern("schedule_stops:*")
    delete_pattern("station_route_memberships:*")
    delete_pattern("route_stations:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")
    
    return {"id": new_schedule.id, "message": "Schedule created successfully"}

@router.put("/admin/schedules/{schedule_id}")
def update_schedule(
    schedule_id: int,
    schedule_data: ScheduleUpdate,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    기존 셔틀 일정을 수정합니다. (관리자 권한 필요)
    """
    # 1. 스케줄 존재 확인
    schedule = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail=f"Schedule with id {schedule_id} not found")
    
    # 2. route_id가 변경되었고 해당 route가 존재하는지 확인
    if schedule_data.route_id is not None:
        route = db.query(ShuttleRoute).filter(ShuttleRoute.id == schedule_data.route_id).first()
        if not route:
            raise HTTPException(status_code=404, detail=f"Route with id {schedule_data.route_id} not found")
        schedule.route_id = schedule_data.route_id
    
    # 3. 다른 필드 업데이트
    if schedule_data.schedule_type is not None:
        schedule.schedule_type = schedule_data.schedule_type
    if schedule_data.start_time is not None:
        schedule.start_time = schedule_data.start_time
    if schedule_data.end_time is not None:
        schedule.end_time = schedule_data.end_time
    
    # 4. stops 업데이트 (있을 경우)
    if schedule_data.stops is not None:
        requested_station_ids = {stop.station_id for stop in schedule_data.stops}
        existing_station_ids = set()
        if requested_station_ids:
            existing_station_ids = {
                station_id for (station_id,) in db.query(ShuttleStation.id).filter(
                    ShuttleStation.id.in_(requested_station_ids)
                ).all()
            }

        # 기존 정류장 정보 삭제
        db.query(ScheduleStop).filter(ScheduleStop.schedule_id == schedule_id).delete()
        
        # 새 정류장 정보 추가
        for stop_data in schedule_data.stops:
            if stop_data.station_id not in existing_station_ids:
                db.rollback()
                raise HTTPException(status_code=404, detail=f"Station with id {stop_data.station_id} not found")
            
            new_stop = ScheduleStop(
                schedule_id=schedule_id,
                station_id=stop_data.station_id,
                arrival_time=stop_data.arrival_time,
                stop_order=stop_data.stop_order
            )
            db.add(new_stop)
    
    # 5. 커밋
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to update schedule: {str(e)}")
    
    # 6. 캐시 무효화
    delete_pattern(f"schedules:*")
    delete_pattern(f"schedules-by-date:*")
    delete_pattern("station_schedules:*")
    delete_pattern("schedule_stops:*")
    delete_pattern("station_route_memberships:*")
    delete_pattern("route_stations:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")
    
    return {"message": "Schedule updated successfully"}

@router.delete("/admin/schedules/{schedule_id}")
def delete_schedule(
    schedule_id: int,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    셔틀 일정을 삭제합니다. (관리자 권한 필요)
    """
    # 1. 스케줄 존재 확인
    schedule = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail=f"Schedule with id {schedule_id} not found")
    
    # 2. 스케줄 삭제
    try:
        db.delete(schedule)  # 관계에 cascade 설정되어 있어 stops도 자동 삭제됨
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete schedule: {str(e)}")
    
    # 3. 캐시 무효화
    delete_pattern(f"schedules:*")
    delete_pattern(f"schedules-by-date:*")
    delete_pattern("station_schedules:*")
    delete_pattern("schedule_stops:*")
    delete_pattern("station_route_memberships:*")
    delete_pattern("route_stations:*")
    delete_pattern(f"{JOURNEY_DESTINATIONS_CACHE_KEY_PREFIX}:*")
    delete_pattern(f"{JOURNEY_CACHE_KEY_PREFIX}:*")
    
    return {"message": "Schedule deleted successfully"}

# 캐시 무효화를 위한 함수 (관리자 API로 추가할 수 있음)
@router.post("/admin/clear-cache")
def clear_shuttle_cache(current_admin = Depends(get_current_admin)):
    """
    모든 셔틀 캐시를 무효화합니다. (관리자 권한 필요)
    """
    deleted_count = delete_pattern("*")
    return {"message": f"{deleted_count}개의 캐시가 무효화되었습니다.", "success": True}

@router.post("/cache/invalidate")
def invalidate_cache(pattern: str = "*", current_admin = Depends(get_current_admin)):
    """
    특정 패턴의 셔틀 캐시를 무효화합니다. (관리자 권한 필요)
    예: 
    - 모든 셔틀 캐시: *
    - 스케줄 캐시: schedules:*
    - 역 캐시: stations:*
    """
    deleted_count = delete_pattern(pattern)
    return {"message": f"{deleted_count}개의 캐시가 무효화되었습니다."}

@router.get("/schedule-exceptions", response_model=List[ScheduleExceptionResponse])
def get_schedule_exceptions(db: Session = Depends(get_db)):
    """
    모든 일정 예외(특별 운행일) 목록을 조회합니다.
    """
    # Redis 캐시 키 생성
    cache_key = "schedule_exceptions"
    
    # Redis 캐시 확인
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data
    
    # 캐시가 없는 경우 DB에서 조회
    exceptions = db.query(
        ScheduleException.id,
        ScheduleException.start_date,
        ScheduleException.end_date,
        ScheduleException.schedule_type,
        ScheduleException.reason,
        ScheduleType.schedule_type_name,
        ScheduleException.is_activate,
        ScheduleException.include_weekday,
        ScheduleException.include_weekday_friday,
        ScheduleException.include_saturday,
        ScheduleException.include_sunday,
        ScheduleException.include_holiday
    ).join(
        ScheduleType, 
        ScheduleException.schedule_type == ScheduleType.schedule_type
    ).order_by(
        ScheduleException.start_date.desc()
    ).all()
    
    # 결과를 직렬화
    result = []
    for exc in exceptions:
        result.append({
            "id": exc.id,
            "start_date": exc.start_date,
            "end_date": exc.end_date,
            "schedule_type": exc.schedule_type,
            "reason": exc.reason,
            "schedule_type_name": exc.schedule_type_name,
            "is_activate": exc.is_activate,
            "include_weekday": exc.include_weekday,
            "include_weekday_friday": exc.include_weekday_friday,
            "include_saturday": exc.include_saturday,
            "include_sunday": exc.include_sunday,
            "include_holiday": exc.include_holiday
        })
    
    # Redis에 응답 데이터 캐싱
    set_cache(cache_key, result)
    
    return result

@router.post("/admin/schedule-exceptions", response_model=ScheduleExceptionResponse)
def create_schedule_exception(
    exception_data: ScheduleExceptionCreate,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    새로운 일정 예외(특별 운행일)를 생성합니다. (관리자 권한 필요)
    """
    # 일정 유형이 존재하는지 확인
    schedule_type = db.query(ScheduleType).filter(
        ScheduleType.schedule_type == exception_data.schedule_type
    ).first()
    
    if not schedule_type:
        raise HTTPException(
            status_code=404,
            detail=f"일정 유형 '{exception_data.schedule_type}'을 찾을 수 없습니다."
        )
    
    # 날짜 유효성 검사
    if exception_data.start_date > exception_data.end_date:
        raise HTTPException(
            status_code=400,
            detail="시작 날짜는 종료 날짜보다 이전이어야 합니다."
        )
    

    
    # 새 예외 일정 생성
    new_exception = ScheduleException(**exception_data.dict())
    db.add(new_exception)
    
    try:
        db.commit()
        db.refresh(new_exception)
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, 
            detail=f"예외 일정 생성 중 오류가 발생했습니다: {str(e)}"
        )
    
    # 캐시 무효화
    delete_pattern("schedule_exceptions")
    invalidate_date_resolution_cache()
    
    # 예외 일정과 일정 유형 이름 함께 반환
    response = {
        "id": new_exception.id,
        "start_date": new_exception.start_date,
        "end_date": new_exception.end_date,
        "schedule_type": new_exception.schedule_type,
        "reason": new_exception.reason,
        "schedule_type_name": schedule_type.schedule_type_name,
        "is_activate": new_exception.is_activate,
        "include_weekday": new_exception.include_weekday,
        "include_weekday_friday": new_exception.include_weekday_friday,
        "include_saturday": new_exception.include_saturday,
        "include_sunday": new_exception.include_sunday,
        "include_holiday": new_exception.include_holiday
    }
    
    return response

@router.put("/admin/schedule-exceptions/{exception_id}", response_model=ScheduleExceptionResponse)
def update_schedule_exception(
    exception_id: int,
    exception_data: ScheduleExceptionUpdate,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    기존 일정 예외(특별 운행일)를 수정합니다. (관리자 권한 필요)
    """
    # 예외 일정이 존재하는지 확인
    exception = db.query(ScheduleException).filter(
        ScheduleException.id == exception_id
    ).first()
    
    if not exception:
        raise HTTPException(
            status_code=404,
            detail=f"예외 일정 ID {exception_id}를 찾을 수 없습니다."
        )
    
    # 날짜 업데이트 (둘 다 제공된 경우에만 검증)
    start_date = exception_data.start_date or exception.start_date
    end_date = exception_data.end_date or exception.end_date
    
    if start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="시작 날짜는 종료 날짜보다 이전이어야 합니다."
        )
    

    
    # 시작 날짜 업데이트
    if exception_data.start_date:
        exception.start_date = exception_data.start_date
    
    # 종료 날짜 업데이트
    if exception_data.end_date:
        exception.end_date = exception_data.end_date
    
    # 일정 유형 변경 시 존재하는지 확인
    schedule_type_name = None
    if exception_data.schedule_type:
        schedule_type = db.query(ScheduleType).filter(
            ScheduleType.schedule_type == exception_data.schedule_type
        ).first()
        
        if not schedule_type:
            raise HTTPException(
                status_code=404,
                detail=f"일정 유형 '{exception_data.schedule_type}'을 찾을 수 없습니다."
            )
        
        exception.schedule_type = exception_data.schedule_type
        schedule_type_name = schedule_type.schedule_type_name
    
    # 이유 업데이트
    if exception_data.reason is not None:
        exception.reason = exception_data.reason
    
    # 상태 업데이트
    if exception_data.is_activate is not None:
        exception.is_activate = exception_data.is_activate
    
    # 요일별 포함 여부 업데이트
    if exception_data.include_weekday is not None:
        exception.include_weekday = exception_data.include_weekday
    
    if exception_data.include_weekday_friday is not None:
        exception.include_weekday_friday = exception_data.include_weekday_friday
    
    if exception_data.include_saturday is not None:
        exception.include_saturday = exception_data.include_saturday
    
    if exception_data.include_sunday is not None:
        exception.include_sunday = exception_data.include_sunday
    
    if exception_data.include_holiday is not None:
        exception.include_holiday = exception_data.include_holiday
    
    try:
        db.commit()
        db.refresh(exception)
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, 
            detail=f"예외 일정 업데이트 중 오류가 발생했습니다: {str(e)}"
        )
    
    # 캐시 무효화
    delete_pattern("schedule_exceptions")
    invalidate_date_resolution_cache()
    
    # 현재 일정 유형 이름 가져오기
    if not schedule_type_name:
        schedule_type = db.query(ScheduleType).filter(
            ScheduleType.schedule_type == exception.schedule_type
        ).first()
        schedule_type_name = schedule_type.schedule_type_name if schedule_type else None
    
    # 응답 준비
    response = {
        "id": exception.id,
        "start_date": exception.start_date,
        "end_date": exception.end_date,
        "schedule_type": exception.schedule_type,
        "reason": exception.reason,
        "schedule_type_name": schedule_type_name,
        "is_activate": exception.is_activate,
        "include_weekday": exception.include_weekday,
        "include_weekday_friday": exception.include_weekday_friday,
        "include_saturday": exception.include_saturday,
        "include_sunday": exception.include_sunday,
        "include_holiday": exception.include_holiday
    }
    
    return response

@router.delete("/admin/schedule-exceptions/{exception_id}")
def delete_schedule_exception(
    exception_id: int,
    db: Session = Depends(get_db),
    current_admin = Depends(get_current_admin)
):
    """
    일정 예외(특별 운행일)를 삭제합니다. (관리자 권한 필요)
    """
    # 예외 일정이 존재하는지 확인
    exception = db.query(ScheduleException).filter(
        ScheduleException.id == exception_id
    ).first()
    
    if not exception:
        raise HTTPException(
            status_code=404,
            detail=f"예외 일정 ID {exception_id}를 찾을 수 없습니다."
        )
    
    # 삭제 진행
    try:
        db.delete(exception)
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, 
            detail=f"예외 일정 삭제 중 오류가 발생했습니다: {str(e)}"
        )
    
    # 캐시 무효화
    delete_pattern("schedule_exceptions")
    invalidate_date_resolution_cache()
    
    return {"message": f"예외 일정 ID {exception_id}가 삭제되었습니다."}

@router.get("/stations/{station_id}/schedules-by-date", response_model=StationSchedulesByDateResponse)
def get_station_schedules_by_date(
    station_id: int,
    date: date,
    db: Session = Depends(get_db)
):
    """
    특정 정류장 ID와 날짜에 따른 셔틀 일정을 조회합니다.
    요일, 공휴일, 예외 일정을 모두 고려하여 해당 날짜에 적용되는 일정을 반환합니다.
    """
    cache_key = f"station_schedules:{station_id}:{date}"
    cached_data = get_cache(cache_key)
    if cached_data is not None:
        return cached_data
    station = db.query(ShuttleStation).filter(
        ShuttleStation.id == station_id
    ).first()
    if not station:
        raise HTTPException(
            status_code=404,
            detail=f"Station with id {station_id} not found"
        )
    # schedule_type 결정 (유틸 함수 사용)
    schedule_type, schedule_type_name = resolve_schedule_type(db, date)
    schedules = db.query(
        Schedule.id.label('schedule_id'),
        Schedule.route_id,
        ShuttleStation.name.label('station_name'),
        ScheduleStop.arrival_time,
        ScheduleStop.stop_order,
        Schedule.schedule_type
    ).join(
        ScheduleStop, Schedule.id == ScheduleStop.schedule_id
    ).join(
        ShuttleStation, ScheduleStop.station_id == ShuttleStation.id
    ).filter(
        ScheduleStop.station_id == station_id,
        Schedule.schedule_type == schedule_type
    ).order_by(
        Schedule.route_id,
        Schedule.start_time,
        ScheduleStop.stop_order
    ).all()
    schedules_list = []
    if schedules:
        schedules_list = [
            {
                "schedule_id": schedule.schedule_id,
                "route_id": schedule.route_id,
                "station_name": schedule.station_name,
                "arrival_time": schedule.arrival_time.isoformat() if hasattr(schedule.arrival_time, 'isoformat') else schedule.arrival_time,
                "stop_order": schedule.stop_order,
                "schedule_type": schedule.schedule_type
            } for schedule in schedules
        ]
    response = {
        "schedule_type": schedule_type,
        "schedule_type_name": schedule_type_name,
        "date": date.isoformat(),
        "station_id": station_id,
        "station_name": station.name,
        "schedules": schedules_list
    }
    set_cache(cache_key, response)
    return response


# --- 셔틀 지연 제보 ---------------------------------------------------------
def _raise_shuttle_delay_error(exc: ShuttleDelayError) -> None:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": exc.message},
    ) from exc


@router.post("/delay-reports", response_model=ShuttleDelayReportResponse)
def create_shuttle_delay_report(
    payload: ShuttleDelayReportRequest,
    request: Request,
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
    db: Session = Depends(get_db),
):
    """익명 정류장 제보. 위치는 앱이 기기 안에서만 확인하고 서버에는 보내지 않는다."""
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else None)
    try:
        return submit_report(
            db,
            route_ids=payload.route_ids,
            station_id=payload.station_id,
            report_type=payload.report_type,
            mode=payload.mode,
            waited_minutes=payload.waited_minutes,
            full=payload.full,
            elapsed_seconds=payload.elapsed_seconds,
            client_report_id=payload.client_report_id,
            stop_order_hint=payload.stop_order_hint,
            hint_schedule_id=payload.hint_schedule_id,
            device_id_raw=x_device_id,
            ip=ip,
        )
    except ShuttleDelayError as exc:
        _raise_shuttle_delay_error(exc)


@router.delete("/delay-reports/{client_report_id}", status_code=204)
def delete_shuttle_delay_report(
    client_report_id: str,
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
    db: Session = Depends(get_db),
):
    """방금 낸 제보 취소. 같은 기기가 2분 안에만 지울 수 있다."""
    try:
        withdraw_report(db, client_report_id=client_report_id, device_id_raw=x_device_id)
    except ShuttleDelayError as exc:
        _raise_shuttle_delay_error(exc)
    return Response(status_code=204)


@router.get("/delays", response_model=ShuttleDelaysResponse)
def get_shuttle_delays(
    response: Response,
    service_date: date = Query(..., alias="date"),
    db: Session = Depends(get_db),
):
    """그날 정류장별 실시간 제보와 회차를 헷갈릴 일 없는 회차 지연·결행. 앱이 오늘 화면에서 폴링한다."""
    response.headers["Cache-Control"] = "no-store"
    return get_delays_for_date(db, service_date)
