from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from models.city_bus import CityBusRoute
from models.emergency_notice import EmergencyNotice
from models.holiday import Holiday
from models.notice import Notice
from models.shuttle import ShuttleRoute, ShuttleStation
from models.subway_schedule import SubwaySchedule
from routers import bus as bus_router
from routers import shuttle as shuttle_router
from routers import subway as subway_router
from schemas.weather import WeatherForecastResponse
from services.ai_time_parser import (
    CLOCK_PATTERN,
    KOREAN_HOUR_WORD_MAP,
    format_date_label,
    format_hm,
    is_here_word,
    normalize_place,
    parse_korean_clock,
    parse_shuttle_constraints,
    resolve_korean_date,
    weekday_korean,
)
from services.ai_guides import (
    LOST_CONTACT_TOPIC,
    MAX_GUIDE_CANDIDATES,
    Guide,
    find_guides,
    load_active_guides,
)
from services.app_settings import is_weather_enabled
from services.holiday import is_holiday
from services.weather_kma import KST
from services.weather_store import get_state as get_weather_state
from services.weather_view import build_forecast_view


logger = logging.getLogger(__name__)

SUPPORTED_SUBWAY_STATIONS = {"아산", "천안"}

_SHUTTLE_ALIASES: dict[str, list[str]] = {
    "아캠": ["아산캠퍼스"],
    "아산캠": ["아산캠퍼스"],
    "아산캠퍼스": ["아산캠퍼스"],
    "천캠": ["천안캠퍼스"],
    "천안캠": ["천안캠퍼스"],
    "천안캠퍼스": ["천안캠퍼스"],
    "ktx": ["천안아산역", "천안아산"],
    "ktx역": ["천안아산역", "천안아산"],
    "천안아산": ["천안아산역", "천안아산"],
    "천안아산역": ["천안아산역", "천안아산"],
    "아산역": ["천안아산역", "아산역"],
    "터미널": ["천안터미널", "아산터미널", "터미널"],
    "온양": ["온양온천역", "온양온천"],
    "배방": ["배방역", "배방"],
}

_CITY_BUS_STOP_ALIASES: dict[str, list[str]] = {
    "천안아산": ["천안아산역", "아산역 건너", "아산역"],
    "ktx": ["천안아산역", "아산역 건너", "아산역"],
    "아산역": ["아산역 건너", "아산역", "천안아산역"],
    "온양": ["온양온천역", "온양온천", "시외버스터미널"],
    "아산터미널": ["시외버스터미널", "아산고속버스터미널", "아산시외버스터미널"],
    "천안터미널": ["종합터미널", "고속터미널", "천안터미널", "신부동"],
    "터미널": ["종합터미널", "고속터미널", "시외버스터미널", "터미널"],
    "천안역": ["천안역동부광장", "천안역서부광장", "천안역"],
    "배방": ["배방역", "배방환승"],
    "탕정": ["탕정역", "지중해마을", "탕정"],
    "지중해마을": ["지중해마을", "탕정면사무소"],
    "두정": ["두정역", "두정도서관", "두정"],
    "아산캠퍼스": ["호서대학교", "호서대"],
    "아캠": ["호서대학교", "호서대"],
    "천안캠퍼스": ["호서대(천안)", "호서대천안", "각원사"],
    "천캠": ["호서대(천안)", "호서대천안", "각원사"],
}

_CAMPUS_KEYWORDS = ("아캠", "아산캠", "천캠", "천안캠", "호서", "학교")


@dataclass
class ToolExecutionResult:
    payload: dict[str, Any]
    card: dict[str, Any] | None = None
    clarification: dict[str, Any] | None = None
    detail: str | None = None
    # 답변 검증·캐시 판정용 원본 안내. LLM payload에는 넣지 않는다.
    guides: list[Guide] = field(default_factory=list)
    # 그중 질문과 가장 잘 맞는 안내. 모델 답변을 쓸 수 없을 때 본문을 그대로 보여 준다.
    best_guides: list[Guide] = field(default_factory=list)
    # 카드에 없는 내용까지 담은 사실 요약과, 모델 답변을 쓸 수 없을 때 대신 보여 줄 문장.
    facts: str = ""
    fallback_text: str = ""


def _is_campus_word(norm: str) -> bool:
    return any(k in norm for k in _CAMPUS_KEYWORDS)


def _is_show_all(raw: str | None) -> bool:
    if not raw:
        return False
    norm = normalize_place(raw)
    return norm in ("전체", "모두", "전부", "all", "전체시간표")


def _logical_shuttle_name(raw_name: str) -> str:
    if raw_name in shuttle_router.STATION_LOGICAL_NAME_ALIASES:
        return shuttle_router.STATION_LOGICAL_NAME_ALIASES[raw_name]
    cleaned = shuttle_router.STATION_DIRECTION_SUFFIX_PATTERN.sub("", raw_name).strip()
    return re.sub(r"\s*\[(출발|도착)\]\s*$", "", cleaned).strip()


_CAMPUS_STATIONS = ("아산캠퍼스", "천안캠퍼스")


def _match_shuttle_station(
    stations: list[tuple[int, str]],
    query: str,
) -> tuple[int, str] | None:
    q_norm = normalize_place(query)
    if not q_norm:
        return None
    candidates = [q_norm]
    for alias, targets in _SHUTTLE_ALIASES.items():
        if q_norm == alias or alias in q_norm:
            candidates.extend(normalize_place(t) for t in targets)

    for cand in candidates:
        for sid, name in stations:
            if normalize_place(name) == cand:
                return (sid, name)
    for cand in candidates:
        for sid, name in stations:
            n = normalize_place(name)
            if cand in n or (len(n) >= 2 and n in cand):
                return (sid, name)
    return None


def _parse_hhmm_to_dt(target_day: date, raw: str, tz: Any) -> datetime | None:
    m = re.match(r"^(\d{1,2}):(\d{2})", (raw or "").strip())
    if not m:
        return None
    h, minute = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= minute <= 59:
        return datetime(target_day.year, target_day.month, target_day.day, h, minute, tzinfo=tz)
    return None


def _minutes_left(dep: datetime, now: datetime) -> int | None:
    if dep <= now:
        return None
    diff_sec = (dep - now).total_seconds()
    return max(1, min(9999, int((diff_sec + 59) // 60)))


# ---------------------------------------------------------------------------
# 1) get_shuttle
# ---------------------------------------------------------------------------
def _off_day_kind(db: Session, day: date) -> str | None:
    """운행이 없는 날의 이유로 말할 수 있는 날짜 구분. 평일이면 None."""
    holiday = (
        db.query(Holiday.name)
        .filter(Holiday.holiday_date == day, Holiday.is_active.is_(True))
        .first()
        if is_holiday(db, day)
        else None
    )
    if holiday:
        return f"공휴일({holiday[0]})"
    return f"{weekday_korean(day.weekday())}요일" if day.weekday() >= 5 else None


_MONTH_DAY_PATTERN = re.compile(r"(\d{1,2})월\s*(\d{1,2})일")


def off_day_notes(db: Session, text: str, today: date) -> str:
    """대화에 나온 날짜 중 공휴일·주말을 알려 준다. "왜 없어?"처럼 날짜를 생략한 질문의 근거가 된다."""
    notes: list[str] = []
    for month, day in dict.fromkeys(_MONTH_DAY_PATTERN.findall(text)):
        try:
            target = date(today.year, int(month), int(day))
            # 12월에 말하는 1월은 다음 해다.
            if (today - target).days > 180:
                target = target.replace(year=today.year + 1)
        except ValueError:
            continue
        if kind := _off_day_kind(db, target):
            notes.append(f"{target.month}월 {target.day}일은 {kind}")
    return ", ".join(notes[:3])


def run_get_shuttle(
    *,
    db: Session,
    args: dict[str, Any],
    default_campus: str,
    user_message: str,
    now: datetime,
) -> ToolExecutionResult:
    constraints = parse_shuttle_constraints(user_message, now)
    origin_input = (args.get("origin") or "").strip() or None
    raw_dest = (args.get("destination") or "").strip() or None
    dest_input = None if _is_show_all(raw_dest) else raw_dest

    # 날짜 교차 검증 (요일·상대 날짜 보정)
    raw_date = (args.get("date") or "").strip() or None
    parsed_arg_date = resolve_korean_date(raw_date, now) if raw_date else None
    if constraints.resolved_date is not None:
        expected = constraints.resolved_date
        if (
            parsed_arg_date is None
            or (expected.explicit_weekday is not None and parsed_arg_date.weekday != expected.explicit_weekday)
            or parsed_arg_date.date_str != expected.date_str
        ):
            effective_date = expected.target_date
        else:
            effective_date = parsed_arg_date.target_date
    elif parsed_arg_date is not None:
        effective_date = parsed_arg_date.target_date
    else:
        effective_date = now.date()

    is_today = effective_date == now.date()
    date_label = format_date_label(effective_date, now)

    def _norm_time(val: Any) -> str | None:
        if not val or not str(val).strip():
            return None
        dt = parse_korean_clock(
            datetime(effective_date.year, effective_date.month, effective_date.day, tzinfo=now.tzinfo),
            str(val),
            now=now,
            infer_campus_am_pm=True,
        )
        return format_hm(dt) if dt else str(val).strip()

    arg_after = _norm_time(args.get("afterTime"))
    arg_before = _norm_time(args.get("beforeTime"))
    arg_arrive = _norm_time(args.get("arriveBy"))

    # Gemini가 명시적으로 계산해 넘긴 시각 인자를 최우선으로 신뢰하고,
    # 모델이 비웠을 때만 정규식 파서 결과를 보조로 사용한다.
    after_str = arg_after or constraints.after_time
    arrive_str = arg_arrive or constraints.arrive_by
    before_str = None if arrive_str else (arg_before or constraints.before_time)
    intent = "arriveBy" if arrive_str else constraints.intent

    # 활성 정류장 목록 로드
    raw_stations = (
        db.query(ShuttleStation)
        .filter(ShuttleStation.is_active.is_(True))
        .order_by(ShuttleStation.id)
        .all()
    )
    logical_stations: list[tuple[int, str]] = []
    seen_logical: set[str] = set()
    for st in raw_stations:
        lname = _logical_shuttle_name(st.name)
        if lname not in seen_logical:
            seen_logical.add(lname)
            logical_stations.append((st.id, lname))

    campus = "천안" if origin_input and ("천안" in origin_input or "천캠" in origin_input) else (
        "아산" if origin_input and ("아산" in origin_input or "아캠" in origin_input) else default_campus
    )
    origin_query = origin_input or f"{campus}캠퍼스"

    after_dt = _parse_hhmm_to_dt(effective_date, after_str, now.tzinfo) if after_str else None
    before_dt = _parse_hhmm_to_dt(effective_date, before_str, now.tzinfo) if before_str else None
    arrive_dt = _parse_hhmm_to_dt(effective_date, arrive_str, now.tzinfo) if arrive_str else None
    if is_today and after_dt is not None and after_dt < now:
        # "오늘 오후"를 오후에 물어도 이미 떠난 편은 보여 주지 않는다.
        after_dt = after_str = None

    if not dest_input and origin_input:
        # 역·정류장에서 출발하는데 목적지가 없으면 그곳에서 갈 수 있는 캠퍼스(기본 캠퍼스 우선)로 본다.
        stop_match = _match_shuttle_station(logical_stations, origin_input)
        if stop_match is not None and stop_match[1] not in _CAMPUS_STATIONS:
            reachable_names = {
                _logical_shuttle_name(str(d["station_name"]))
                for d in shuttle_router.get_journey_destinations(
                    origin_station_id=stop_match[0], date=effective_date, db=db
                )
            }
            other_campus = "아산" if default_campus == "천안" else "천안"
            dest_input = next(
                (f"{c}캠퍼스" for c in (default_campus, other_campus) if f"{c}캠퍼스" in reachable_names), None
            )

    if dest_input:
        origin_match = _match_shuttle_station(logical_stations, origin_query)
        # "아캠 가는 셔틀"처럼 기본 출발 캠퍼스가 목적지면 반대편 캠퍼스에서 출발하는 편을 보여 준다.
        same_campus = origin_match is not None and origin_match[1] in _CAMPUS_STATIONS
        if same_campus and _match_shuttle_station(logical_stations, dest_input) == origin_match:
            origin_query = "천안캠퍼스" if origin_match[1] == "아산캠퍼스" else "아산캠퍼스"
            origin_match = _match_shuttle_station(logical_stations, origin_query)
        if origin_match is None:
            return ToolExecutionResult(
                payload={
                    "matched": False,
                    "reason": f"출발 정류장({origin_query})을 찾지 못했습니다.",
                },
                detail="출발 정류장 매칭 실패",
            )
        origin_id, origin_name = origin_match
        reachable = shuttle_router.get_journey_destinations(
            origin_station_id=origin_id,
            date=effective_date,
            db=db,
        )
        reachable_pairs = [
            (int(d["station_id"]), _logical_shuttle_name(str(d["station_name"])))
            for d in reachable
        ]
        # 갈 수 있는 곳이 하나도 없으면 노선이 없는 게 아니라 그날 운행이 없는 것이다.
        dest_match = _match_shuttle_station(reachable_pairs or logical_stations, dest_input)
        if dest_match is None:
            dest_names = [name for _, name in reachable_pairs[:5]]
            base_question = re.sub(r"\n\([^()\n]+\)\s*$", "", user_message.strip()).strip()
            chips = [
                {
                    "label": n,
                    "prompt": (
                        f"{base_question}\n({origin_name}에서 {n} 가는 셔틀)"
                        if base_question
                        else f"{origin_name}에서 {n} 가는 셔틀 알려줘"
                    ),
                }
                for n in dest_names
            ]
            return ToolExecutionResult(
                payload={
                    "matched": False,
                    "origin": origin_name,
                    "requestedDestination": dest_input,
                    "reason": f"{origin_name}에서 {dest_input} 방면 직통 셔틀을 찾지 못했습니다.",
                    "reachableDestinations": dest_names,
                },
                clarification={
                    "question": f"{origin_name}에서 {dest_input} 방면 직통 셔틀이 없어요. 아래 목적지 중 어디로 가세요?",
                    "suggestions": chips,
                }
                if chips
                else None,
                detail="직통 셔틀 없음",
            )
        dest_id, dest_name = dest_match
        if dest_id == origin_id:
            return ToolExecutionResult(
                payload={"matched": False, "reason": "출발지와 도착지가 같습니다."},
                detail="출발지=도착지",
            )

        res = shuttle_router.get_journeys(
            origin_station_id=origin_id,
            destination_station_id=dest_id,
            date=effective_date,
            db=db,
        )
        journeys_raw = res.get("journeys", [])
        parsed: list[tuple[dict[str, Any], datetime, datetime | None]] = []
        for j in journeys_raw:
            dep = _parse_hhmm_to_dt(effective_date, str(j.get("origin_arrival_time", "")), now.tzinfo)
            if dep is None:
                continue
            arr = _parse_hhmm_to_dt(effective_date, str(j.get("destination_arrival_time", "")), now.tzinfo)
            parsed.append((j, dep, arr))
        parsed.sort(key=lambda item: item[1])

        if intent == "first":
            filtered = parsed[:1]
        elif intent == "last":
            filtered = parsed[-1:]
        elif intent == "arriveBy" and arrive_dt is not None:
            filtered = [
                item
                for item in parsed
                if (item[1] >= after_dt if after_dt else (not is_today or item[1] > now))
                and (before_dt is None or item[1] <= before_dt)
                and item[2] is not None
                and item[2] <= arrive_dt
            ]
            filtered.sort(key=lambda item: item[1], reverse=True)
        else:
            upcoming = [
                item for item in parsed if (item[1] >= after_dt if after_dt else (not is_today or item[1] > now))
            ]
            filtered = [item for item in upcoming if before_dt is None or item[1] <= before_dt]
            if not filtered and after_dt and before_dt and not constraints.before_time:
                # '2시쯤'에 모델이 붙인 상한 때문에 하나도 없으면 그다음 편을 보여 준다.
                filtered, before_dt, before_str = upcoming, None, None

        last_dep_dt = parsed[-1][1] if parsed else None

        def _to_item(item: tuple[dict[str, Any], datetime, datetime | None]) -> dict[str, Any]:
            j, dep, arr = item
            out: dict[str, Any] = {
                "routeName": j.get("route_name", ""),
                "departureTime": format_hm(dep),
                "arrivalTime": format_hm(arr) if arr else str(j.get("destination_arrival_time", ""))[:5],
                "durationMinutes": int(j.get("duration_minutes") or 0),
                "isLastBus": last_dep_dt is not None and dep == last_dep_dt,
            }
            if is_today:
                ml = _minutes_left(dep, now)
                if ml is not None:
                    out["minutesLeft"] = ml
            return out

        limit = 1 if intent in ("first", "last") else 4
        card_items = [_to_item(x) for x in filtered[:limit]]
        if filtered:
            prev_raw = next((item for item in reversed(parsed) if item[1] < filtered[0][1]), None)
        elif after_dt is not None:
            prev_raw = next((item for item in reversed(parsed) if item[1] < after_dt), None)
        else:
            prev_raw = parsed[-1] if parsed else None
        last_dep = format_hm(parsed[-1][1]) if parsed else None
        resolved_origin = _logical_shuttle_name(str(res.get("origin_station_name", origin_name)))
        resolved_dest = _logical_shuttle_name(str(res.get("destination_station_name", dest_name)))
        sched_type_name = str(res.get("schedule_type_name", ""))

        card = {
            "type": "shuttle_journey",
            "origin": resolved_origin,
            "destination": resolved_dest,
            "dateLabel": date_label,
            "scheduleType": sched_type_name,
            "totalCount": len(parsed),
            "journeys": card_items,
            "lastDeparture": last_dep,
            "afterTime": after_str,
            "arriveBy": arrive_str,
            "intent": intent,
            "matchingCount": len(filtered),
        }
        if prev_raw is not None:
            card["previousJourney"] = _to_item(prev_raw)
        payload: dict[str, Any] = {
            "matched": True,
            "intent": intent,
            "origin": resolved_origin,
            "destination": resolved_dest,
            "date": effective_date.isoformat(),
            "dateLabel": date_label,
            "scheduleType": sched_type_name,
            "totalJourneys": len(parsed),
            "matchingCount": len(filtered),
            "journeys": card_items[:3],
        }
        if after_str:
            payload["afterTime"] = after_str
        if arrive_str:
            payload["arriveBy"] = arrive_str
        # 앞의 몇 편만 보내므로, 그 뒤로 운행이 없다고 잘못 답하지 않게 막차를 함께 알린다.
        if last_dep:
            payload["lastDeparture"] = last_dep
        if not parsed and (day_kind := _off_day_kind(db, effective_date)):
            payload["dayKind"] = day_kind

        detail = (
            f"{resolved_origin} → {resolved_dest} · "
            + (
                f"{card_items[0]['departureTime']}→{card_items[0]['arrivalTime']} 등 {len(filtered)}편"
                if card_items
                else "조건에 맞는 편 없음"
            )
        )
        return ToolExecutionResult(payload=payload, card=card, detail=detail)

    # 목적지 없음 -> 캠퍼스 출발 전체 시간표
    origin_match = _match_shuttle_station(logical_stations, origin_query)
    if origin_match is None:
        return ToolExecutionResult(
            payload={"matched": False, "reason": f"{origin_query} 정류장을 찾지 못했습니다."},
            detail="정류장 매칭 실패",
        )
    origin_id, origin_name = origin_match
    # 같은 이름의 [도착] 정류장 시각은 도착 시각이므로 [출발] 정류장을 쓴다.
    origin_id = next(
        (st.id for st in raw_stations if "[출발]" in st.name and _logical_shuttle_name(st.name) == origin_name),
        origin_id,
    )
    sched_data = shuttle_router.get_station_schedules_by_date(
        station_id=origin_id,
        date=effective_date,
        db=db,
    )
    route_names = {r.id: r.route_name for r in db.query(ShuttleRoute).all()}
    rows = sched_data.get("schedules", [])
    parsed_deps: list[tuple[str, datetime]] = []
    for row in rows:
        dep = _parse_hhmm_to_dt(effective_date, str(row.get("arrival_time", "")), now.tzinfo)
        if dep is None:
            continue
        rname = route_names.get(int(row.get("route_id", 0)), "셔틀")
        parsed_deps.append((rname, dep))
    parsed_deps.sort(key=lambda x: x[1])

    if intent == "first":
        filtered_deps = parsed_deps[:1]
    elif intent == "last":
        filtered_deps = parsed_deps[-1:]
    else:
        filtered_deps = [
            item
            for item in parsed_deps
            if (item[1] >= after_dt if after_dt else (not is_today or item[1] > now))
            and (before_dt is None or item[1] <= before_dt)
        ]

    last_dep_all_dt = parsed_deps[-1][1] if parsed_deps else None

    def _to_dep_item(item: tuple[str, datetime]) -> dict[str, Any]:
        rname, dep = item
        entry: dict[str, Any] = {
            "departureTime": format_hm(dep),
            "routeName": rname,
            "isLastBus": last_dep_all_dt is not None and dep == last_dep_all_dt,
        }
        if is_today:
            ml = _minutes_left(dep, now)
            if ml is not None:
                entry["minutesLeft"] = ml
        return entry

    dep_items = [_to_dep_item(item) for item in filtered_deps[:5]]
    if filtered_deps:
        prev_dep_raw = next((item for item in reversed(parsed_deps) if item[1] < filtered_deps[0][1]), None)
    elif after_dt is not None:
        prev_dep_raw = next((item for item in reversed(parsed_deps) if item[1] < after_dt), None)
    else:
        prev_dep_raw = parsed_deps[-1] if parsed_deps else None

    last_dep = format_hm(parsed_deps[-1][1]) if parsed_deps else None
    sched_type_name = str(sched_data.get("schedule_type_name", ""))
    card = {
        "type": "shuttle_departures",
        "campus": campus,
        "dateLabel": date_label,
        "scheduleType": sched_type_name,
        "totalCount": len(parsed_deps),
        "departures": dep_items,
        "lastDeparture": last_dep,
        "afterTime": after_str,
        "intent": intent,
        "matchingCount": len(filtered_deps),
    }
    if prev_dep_raw is not None:
        card["previousDeparture"] = _to_dep_item(prev_dep_raw)
    payload = {
        "campus": campus,
        "date": effective_date.isoformat(),
        "dateLabel": date_label,
        "scheduleType": sched_type_name,
        "intent": intent,
        "matchingCount": len(filtered_deps),
        "upcoming": dep_items[:4],
    }
    if not dep_items and last_dep:
        payload["lastDeparture"] = last_dep
    if not parsed_deps and (day_kind := _off_day_kind(db, effective_date)):
        payload["dayKind"] = day_kind
    detail = f"{campus}캠퍼스 · {len(filtered_deps)}편"
    return ToolExecutionResult(payload=payload, card=card, detail=detail)


# ---------------------------------------------------------------------------
# 2) get_city_bus
# ---------------------------------------------------------------------------
def _stop_keywords(query: str) -> list[str]:
    norm = normalize_place(query)
    out = [norm]
    for k, vals in _CITY_BUS_STOP_ALIASES.items():
        if k in norm or norm in k:
            out.extend(vals)
    return list(dict.fromkeys(out))


def _load_route_stops(db: Session, route_key: str) -> list[tuple[str, int]]:
    row = db.get(CityBusRoute, route_key)
    if row is None or not isinstance(row.stops_json, dict):
        return []
    body = row.stops_json.get("response", {}).get("body", {})
    items = body.get("items", {}).get("item", [])
    if isinstance(items, dict):
        items = [items]
    stops: list[tuple[str, int]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("nodenm") or "").strip()
        try:
            ord_val = int(item.get("nodeord"))
        except (TypeError, ValueError):
            continue
        if name:
            stops.append((name, ord_val))
    stops.sort(key=lambda x: x[1])
    return stops


def _find_stop_index(stops: list[tuple[str, int]], query: str) -> int | None:
    keywords = _stop_keywords(query)
    for kw in keywords:
        kn = normalize_place(kw)
        if not kn:
            continue
        for idx, (sname, _) in enumerate(stops):
            if normalize_place(sname) == kn:
                return idx
    for kw in keywords:
        kn = normalize_place(kw)
        if len(kn) < 2:
            continue
        for idx, (sname, _) in enumerate(stops):
            if kn in normalize_place(sname):
                return idx
    return None


async def run_get_city_bus(
    *,
    db: Session,
    args: dict[str, Any],
    default_campus: str,
    user_message: str,
    now: datetime,
) -> ToolExecutionResult:
    constraints = parse_shuttle_constraints(user_message, now)
    origin_filter = (args.get("origin") or "").strip() or None
    if is_here_word(origin_filter):
        origin_filter = None
    raw_dest = (args.get("destination") or "").strip() or None
    destination = None if _is_show_all(raw_dest) else raw_dest

    # "A에서 B" 원문 파싱 보강 (동사/노선번호/시간 표현을 목적지로 오인하지 않도록 제외)
    m_ft = re.search(r"([가-힣a-zA-Z0-9()]+)\s*(?:에서|발)\s*([가-힣a-zA-Z0-9()]+)", user_message)
    inferred_campus: str | None = None
    _non_dest_re = re.compile(
        r"^(?:나가는|출발(?:하는)?|가는|타는|오는|다음|첫차|막차|오늘|내일|모레|지금|전체|시간표|순환5|\d+(?:번|시|분)?)$"
    )
    if m_ft:
        po, pd = m_ft.group(1).strip(), m_ft.group(2).strip()
        if pd and "시내" not in pd and "버스" not in pd:
            on, dn = normalize_place(po), normalize_place(pd)
            if _is_campus_word(dn) and not _is_campus_word(on):
                origin_filter, destination = po, pd
            elif _is_campus_word(on) and not _is_campus_word(dn):
                origin_filter = None
                if not _non_dest_re.match(pd):
                    destination = pd
                if "천캠" in on or "천안캠" in on:
                    inferred_campus = "천안"
                elif "아캠" in on or "아산캠" in on:
                    inferred_campus = "아산"

    # 노선 번호 필터
    m_rnum = re.search(r"(순환\s*5|\b(?:1000|810|820|821|822|24|81)(?=\s*번|\b))", user_message)
    route_num_filter = re.sub(r"\s+", "", m_rnum.group(1)) if m_rnum else None

    asks_location = bool(
        re.search(r"어디|위치|실시간|몇\s*정거장|오는\s*중|오고\s*있|지나갔|언제\s*와|언제\s*도착", user_message)
    )
    mentions_outbound = bool(
        re.search(r"(?:가는|방면|행|쪽으로|까지|캠퍼스에서|아캠에서|천캠에서|호서대에서|학교에서)", user_message)
    )
    if (
        asks_location
        and not origin_filter
        and destination
        and not _is_campus_word(normalize_place(destination))
        and not mentions_outbound
    ):
        origin_filter = destination
        destination = None

    arg_campus = (args.get("campus") or "").strip()
    campus = inferred_campus or (
        "천안" if ("천안" in arg_campus or "천캠" in arg_campus) else (
            "아산" if ("아산" in arg_campus or "아캠" in arg_campus) else default_campus
        )
    )

    dest_norm = normalize_place(destination or "")
    orig_norm = normalize_place(origin_filter or "")
    heading_to_campus = _is_campus_word(dest_norm) or (bool(origin_filter) and not destination)

    if "천안캠" in dest_norm or "천캠" in dest_norm:
        target_campus = "천안"
    elif "아산캠" in dest_norm or "아캠" in dest_norm:
        target_campus = "아산"
    elif any(k in (orig_norm or dest_norm) for k in ("천안터미널", "천안역", "두정", "각원사")) or route_num_filter in ("24", "81"):
        target_campus = "천안"
    elif any(k in (orig_norm or dest_norm) for k in ("천안아산", "ktx", "배방", "탕정", "온양", "지중해")) or route_num_filter in ("순환5", "1000", "810", "820", "821", "822"):
        target_campus = "아산"
    else:
        target_campus = campus

    arg_after_bus = str(args.get("afterTime")).strip() if args.get("afterTime") else None
    arg_before_bus = str(args.get("beforeTime")).strip() if args.get("beforeTime") else None
    after_str = arg_after_bus or constraints.after_time
    before_str = arg_before_bus or constraints.before_time
    intent = constraints.intent
    has_explicit_time = bool(after_str or before_str or intent in ("first", "last"))
    location_mode = asks_location or (heading_to_campus and not has_explicit_time)

    # 대상 노선 키 결정
    direction_suffix = "_UP" if heading_to_campus else "_DOWN"
    campus_routes = (
        ("24", "81") if target_campus == "천안" else ("순환5", "1000", "810", "820", "821", "822")
    )
    route_keys = [
        f"{r}{direction_suffix}"
        for r in campus_routes
        if route_num_filter is None or r == route_num_filter
    ]

    reference_stop_query = origin_filter if (heading_to_campus and origin_filter) else f"{target_campus}캠퍼스"
    timetable = bus_router.read_current_timetable() or {}

    if location_mode:
        bus_router.record_http_demand()
        try:
            await bus_router.ensure_unchecked_route_data(tuple(route_keys))
        except Exception as exc:
            logger.warning("City bus live ensure failed: %s", exc)

        live_positions: list[dict[str, Any]] = []
        matched_ref_stop_name: str | None = None
        matched_live_route_keys: list[str] = []

        for rkey in route_keys:
            rname = rkey.replace("_UP", "").replace("_DOWN", "")
            stops = _load_route_stops(db, rkey)
            ref_idx = _find_stop_index(stops, reference_stop_query) if stops else None
            if stops and ref_idx is None:
                continue  # 질문한 정류장을 거치지 않는 노선 제외 (종점 폴백 금지!)
            matched_live_route_keys.append(rkey)
            target_stop_name = stops[ref_idx][0] if (stops and ref_idx is not None) else reference_stop_query
            if matched_ref_stop_name is None and stops and ref_idx is not None:
                matched_ref_stop_name = target_stop_name

            buses = bus_router.get_latest_bus_data(rkey) or []
            for b in buses:
                if not isinstance(b, dict):
                    continue
                st_name = str(b.get("nodenm") or b.get("stationName") or "").strip()
                try:
                    node_ord = int(b.get("nodeord") or b.get("nodeOrd") or 0)
                except (TypeError, ValueError):
                    node_ord = 0
                if not st_name:
                    continue

                stops_until: int | None = None
                if stops and ref_idx is not None:
                    bus_idx = next((i for i, (_, o) in enumerate(stops) if o == node_ord), None)
                    if bus_idx is None:
                        bus_idx = next(
                            (i for i, (sn, _) in enumerate(stops) if normalize_place(sn) == normalize_place(st_name)),
                            None,
                        )
                    if bus_idx is None or bus_idx > ref_idx:
                        continue  # 이미 기준 정류장을 지나친 버스 제외
                    stops_until = ref_idx - bus_idx
                    status_label = (
                        f"{target_stop_name} 부근"
                        if stops_until == 0
                        else f"{target_stop_name}까지 {stops_until}정거장 전"
                    )
                else:
                    status_label = f"{st_name} 운행 중"

                meta = timetable.get(rkey, {})
                live_positions.append(
                    {
                        "routeName": rname,
                        "currentStation": st_name,
                        "statusLabel": status_label,
                        "destination": str(meta.get("종점", "")),
                        "targetStopName": target_stop_name,
                        "stopsUntilTarget": stops_until,
                    }
                )

        live_positions.sort(key=lambda x: x["stopsUntilTarget"] if x["stopsUntilTarget"] is not None else 999)
        top_live = live_positions[:5]
        ref_display = matched_ref_stop_name or reference_stop_query

        # 실시간 모드에서도 기점 다음 출발 1~2편을 함께 제공해 접근 중인 버스가 없을 때 안내 공백을 줄인다.
        next_terminus_deps: list[tuple[datetime, dict[str, Any]]] = []
        for rkey in (matched_live_route_keys or route_keys):
            entry = timetable.get(rkey)
            if not isinstance(entry, dict):
                continue
            rname = rkey.replace("_UP", "").replace("_DOWN", "")
            terminus = str(entry.get("종점", ""))
            origin_stop = str(entry.get("출발지", ""))
            is_direct = bool(
                origin_stop
                and normalize_place(origin_stop) == normalize_place(ref_display)
            )
            route_times = [
                dt
                for t in entry.get("시간표", [])
                if (dt := _parse_hhmm_to_dt(now.date(), str(t), now.tzinfo)) is not None
            ]
            if not route_times:
                continue
            route_times.sort()
            route_last_dt = route_times[-1]
            for dt in route_times:
                if dt <= now:
                    continue
                item: dict[str, Any] = {
                    "routeName": rname,
                    "destination": terminus,
                    "departureTime": format_hm(dt),
                    "origin": origin_stop,
                    "isTerminusDeparture": is_direct,
                    "isLastBus": dt == route_last_dt,
                }
                ml = _minutes_left(dt, now)
                if ml is not None:
                    item["minutesLeft"] = ml
                next_terminus_deps.append((dt, item))
                break
        next_terminus_deps.sort(key=lambda x: x[0])
        live_card_deps = [x[1] for x in next_terminus_deps[:2]]

        card = {
            "type": "city_bus",
            "campus": target_campus,
            "departureOrigin": origin_filter or (f"{target_campus}캠퍼스"),
            "destinationFilter": destination or (f"{target_campus}캠퍼스" if heading_to_campus else None),
            "isHeadingToCampus": heading_to_campus,
            "locationMode": True,
            "referenceStopName": ref_display,
            "departures": live_card_deps,
            "livePositions": top_live,
            "realtimeCount": len(top_live),
            "routeNote": "기점 출발 시간표만 제공돼 실시간 위치를 우선 표시해요.",
        }
        payload: dict[str, Any] = {
            "mode": "live_location",
            "campus": target_campus,
            "direction": "캠퍼스행" if heading_to_campus else "캠퍼스 출발",
            "referenceStop": ref_display,
            "liveCount": len(top_live),
            "liveBuses": top_live,
        }
        if live_card_deps:
            payload["nextTerminusDeparture"] = live_card_deps[0]
        detail = (
            f"{ref_display} 기준 · {top_live[0]['routeName']}번 {top_live[0]['currentStation']} ({top_live[0]['statusLabel']})"
            if top_live
            else f"{ref_display} 기준 접근 중인 버스 없음"
        )
        return ToolExecutionResult(payload=payload, card=card, detail=detail)

    # 시간표 모드
    after_dt = _parse_hhmm_to_dt(now.date(), after_str, now.tzinfo) if after_str else None
    before_dt = _parse_hhmm_to_dt(now.date(), before_str, now.tzinfo) if before_str else None
    all_deps: list[tuple[datetime, dict[str, Any]]] = []
    dest_keywords = _stop_keywords(destination) if (destination and not heading_to_campus) else []
    matched_tt_route_keys: list[str] = []

    for rkey in route_keys:
        entry = timetable.get(rkey)
        if not isinstance(entry, dict):
            continue
        rname = rkey.replace("_UP", "").replace("_DOWN", "")
        terminus = str(entry.get("종점", ""))
        origin_stop = str(entry.get("출발지", ""))
        if dest_keywords:
            # 목적지 필터 적용 (순환5/1000은 KTX 경유)
            haystack = normalize_place(f"{terminus} {origin_stop} {rname}")
            if not any(normalize_place(k) in haystack for k in dest_keywords):
                if not (rname in ("순환5", "1000") and any(k in ("천안아산역", "아산역", "ktx") for k in dest_keywords)):
                    continue
        matched_tt_route_keys.append(rkey)
        parsed_route_dts = [
            dt
            for t in entry.get("시간표", [])
            if (dt := _parse_hhmm_to_dt(now.date(), str(t), now.tzinfo)) is not None
        ]
        if not parsed_route_dts:
            continue
        route_last_dt = max(parsed_route_dts)
        for dt in parsed_route_dts:
            item: dict[str, Any] = {
                "routeName": rname,
                "destination": terminus,
                "departureTime": format_hm(dt),
                "origin": origin_stop,
                "isTerminusDeparture": True,
                "isLastBus": dt == route_last_dt,
            }
            ml = _minutes_left(dt, now)
            if ml is not None:
                item["minutesLeft"] = ml
            all_deps.append((dt, item))

    realtime_count = 0
    for rkey in matched_tt_route_keys:
        buses = bus_router.get_latest_bus_data(rkey) or []
        realtime_count += sum(1 for b in buses if isinstance(b, dict))

    all_deps.sort(key=lambda x: x[0])
    if intent == "first":
        filtered_bus = all_deps[:1]
    elif intent == "last":
        filtered_bus = all_deps[-1:]
    else:
        filtered_bus = [
            x
            for x in all_deps
            if (x[0] >= after_dt if after_dt else x[0] > now)
            and (before_dt is None or x[0] <= before_dt)
        ]

    top_deps = [x[1] for x in filtered_bus[:5]]
    last_dep = format_hm(all_deps[-1][0]) if all_deps else None
    card = (
        {
            "type": "city_bus",
            "campus": target_campus,
            "departureOrigin": origin_filter or f"{target_campus}캠퍼스",
            "destinationFilter": destination,
            "isHeadingToCampus": heading_to_campus,
            "locationMode": False,
            "departures": top_deps,
            "livePositions": [],
            "realtimeCount": realtime_count,
            "afterTime": after_str,
            "lastDeparture": last_dep,
            "intent": intent,
            "matchingCount": len(filtered_bus),
        }
        if (top_deps or all_deps)
        else None
    )
    payload = {
        "mode": "timetable",
        "campus": target_campus,
        "intent": intent,
        "matchingCount": len(filtered_bus),
        "upcoming": top_deps[:4],
    }
    if not top_deps and last_dep:
        payload["lastDeparture"] = last_dep
    detail = (
        f"{target_campus}캠퍼스 · {top_deps[0]['routeName']}번 {top_deps[0]['departureTime']} 등 {len(filtered_bus)}편"
        if top_deps
        else f"{target_campus}캠퍼스 · 조건에 맞는 버스 없음"
    )
    return ToolExecutionResult(payload=payload, card=card, detail=detail)


# ---------------------------------------------------------------------------
# ask_user (역질문)
# ---------------------------------------------------------------------------
# 앱이 선택지·이어받은 경로를 붙여 보낸 "원래 질문\n(선택 조건)" 형태
_SELECTED_CONDITION_RE = re.compile(r"\n\([^()\n]+\)\s*$")


def has_selected_condition(message: str) -> bool:
    return bool(_SELECTED_CONDITION_RE.search(message))


def run_ask_user(*, args: dict[str, Any], user_message: str, allowed: bool) -> ToolExecutionResult:
    """모델이 만든 역질문을 선택 버튼으로 바꾼다. 허용되지 않거나 형식이 틀리면 되묻지 않고 답하게 한다."""
    question = str(args.get("question") or "").strip()
    raw_options = args.get("options")
    options = list(
        dict.fromkeys(
            text
            for option in (raw_options if isinstance(raw_options, list) else [])
            if (text := re.sub(r"[()\s]+", " ", str(option)).strip()) and len(text) <= 30
        )
    )[:4]
    if not allowed or not question or len(question) > 80 or len(options) < 2:
        return ToolExecutionResult(
            payload={"asked": False, "instruction": "Do not ask. Call the relevant tool with defaults and answer now."},
            detail="기본값으로 바로 답변",
        )
    # 요청 길이 제한(300자)에 걸려 선택 조건이 잘리지 않도록 원래 질문을 줄인다.
    base_question = user_message.strip()[:240]
    return ToolExecutionResult(
        payload={"asked": True},
        clarification={
            "question": question,
            "suggestions": [{"label": o, "prompt": f"{base_question}\n({o})"} for o in options],
        },
        detail=" · ".join(options),
    )


# ---------------------------------------------------------------------------
# 3) get_subway
# ---------------------------------------------------------------------------
def _normalize_subway_station(raw: str | None, default_campus: str) -> tuple[str, bool]:
    if not raw or not raw.strip():
        return ("천안" if default_campus == "천안" else "아산"), False
    norm = normalize_place(raw)
    if "천안아산" in norm or "ktx" in norm:
        return "아산", True
    cleaned = re.sub(r"역$", "", raw.strip())
    if cleaned in ("아산", "천안"):
        return cleaned, False
    return cleaned, False


def run_get_subway(
    *,
    db: Session,
    args: dict[str, Any],
    default_campus: str,
    now: datetime,
    user_message: str = "",
) -> ToolExecutionResult:
    raw_station = (args.get("stationName") or "").strip() or None
    station, mapped_from_ktx = _normalize_subway_station(raw_station, default_campus)

    if station not in SUPPORTED_SUBWAY_STATIONS:
        return ToolExecutionResult(
            payload={
                "supported": False,
                "requestedStation": raw_station or station,
                "supportedStations": ["아산", "천안"],
                "message": "1호선 시간표는 아산역(천안아산)과 천안역만 조회할 수 있어요.",
            },
            clarification={
                "question": "1호선은 아산역(천안아산)과 천안역만 조회할 수 있어요. 어느 역을 볼까요?",
                "suggestions": [
                    {"label": "아산역 (천안아산)", "prompt": "아산역 1호선 지하철 시간표 알려줘"},
                    {"label": "천안역", "prompt": "천안역 1호선 지하철 시간표 알려줘"},
                ],
            },
            detail=f"{raw_station or station} · 미지원 역",
        )

    constraints = parse_shuttle_constraints(user_message, now)
    intent = constraints.intent if constraints.intent in ("first", "last") else "next"
    # 질문에 날짜가 있으면 그 날짜를, 없으면 모델이 앞 대화에서 이어 온 날짜를 쓴다.
    raw_date = str(args.get("date") or "").strip()
    resolved_date = constraints.resolved_date or (resolve_korean_date(raw_date, now) if raw_date else None)
    target_date = resolved_date.target_date if resolved_date else now.date()
    target_is_weekend_or_holiday = target_date.weekday() >= 5 or is_holiday(db, target_date)
    raw_day = (args.get("dayType") or "").strip()
    user_mentions_weekday = "평일" in user_message
    user_mentions_weekend = "주말" in user_message
    if user_mentions_weekday and not user_mentions_weekend:
        day_type = "평일"
    elif user_mentions_weekday and user_mentions_weekend:
        day_type = raw_day if raw_day in ("평일", "주말") else ("주말" if target_is_weekend_or_holiday else "평일")
    elif target_is_weekend_or_holiday:
        # 평일 공휴일에도 모델이 '평일'을 넘기지 않도록 주말 시간표를 강제한다.
        day_type = "주말"
    elif user_mentions_weekend or target_date == now.date():
        day_type = raw_day if raw_day in ("평일", "주말") else "평일"
    else:
        # 다른 날짜가 정해졌으면 모델의 요일 구분보다 날짜를 따른다.
        day_type = "평일"
    # 방향은 모델이 고른 대로 쓴다. "양방향"이거나 비었으면 두 방향을 모두 보여 준다.
    raw_dir = (args.get("direction") or "").strip()
    want_up = any(k in raw_dir for k in ("상행", "서울", "청량리", "광운대", "수원"))
    want_down = any(k in raw_dir for k in ("하행", "신창", "온양"))

    def _in_service_day(dt: datetime | None) -> datetime | None:
        """자정을 넘긴 시각(00:01 등)은 그날 운행의 맨 끝으로 본다. 지금이 새벽이면 곧 올 열차이므로 그대로 둔다."""
        if dt is None or dt.hour >= 4 or (target_date == now.date() and now.hour < 4):
            return dt
        return dt + timedelta(days=1)

    after_dt = _in_service_day(
        parse_korean_clock(now, str(args.get("afterTime")), now=now, infer_campus_am_pm=True)
        if args.get("afterTime")
        else None
    )
    if target_date == now.date() and after_dt is not None and after_dt < now:
        after_dt = None
    before_dt = _in_service_day(
        parse_korean_clock(now, str(args.get("beforeTime")), now=now, infer_campus_am_pm=True)
        if args.get("beforeTime")
        else None
    )

    rows = (
        db.query(SubwaySchedule)
        .filter(
            SubwaySchedule.station_name == station,
            SubwaySchedule.day_type == day_type,
        )
        .all()
    )

    # 내일·주말 막차를 물었을 때 오늘 기준의 남은 시간을 붙이지 않는다.
    today_is_weekend_or_holiday = now.date().weekday() >= 5 or is_holiday(db, now.date())
    is_today = target_date == now.date() and day_type == ("주말" if today_is_weekend_or_holiday else "평일")
    # 자정을 넘긴 열차(00:01 등)는 전날 운행의 막차이므로 첫차·막차는 새벽 4시를 하루의 시작으로 본다.
    service_date = (now - timedelta(hours=4)).date()
    by_dir: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
    for row in rows:
        direction = row.up_down_type or "상행"
        is_up = "상행" in direction or "up" in direction.lower()
        if want_up and not want_down and not is_up:
            continue
        if want_down and not want_up and is_up:
            continue
        dt = _parse_hhmm_to_dt(now.date(), str(row.departure_time or ""), now.tzinfo)
        if dt is None:
            continue
        if intent != "next":
            dt = datetime.combine(
                service_date + timedelta(days=1 if dt.hour < 4 else 0), dt.time(), tzinfo=now.tzinfo
            )
        else:
            dt = _in_service_day(dt)
            if after_dt is not None:
                if dt < after_dt:
                    continue
            elif dt <= now and target_date == now.date():
                continue
            if before_dt is not None and dt > before_dt:
                continue
        item: dict[str, Any] = {
            "departureTime": format_hm(dt),
            "destination": row.arrival_station or "",
            "isExpress": bool(row.is_express),
        }
        ml = _minutes_left(dt, now) if is_today else None
        if ml is not None:
            item["minutesLeft"] = ml
        by_dir.setdefault(direction, []).append((dt, item))

    card_trains_by_dir: dict[str, list[dict[str, Any]]] = {}
    trains_by_dir: dict[str, list[dict[str, Any]]] = {}
    for direction, items in by_dir.items():
        items.sort(key=lambda x: x[0])
        if intent == "first":
            items = items[:1]
        elif intent == "last":
            items = items[-1:]
        card_trains_by_dir[direction] = [x[1] for x in items[:4]]
        trains_by_dir[direction] = [x[1] for x in items[:3]]

    # 실시간 도착 정보도 Redis에 있으면 현재 기준 조회 시 카드/참고 필드로 붙인다.
    shows_live = intent == "next" and target_date == now.date()
    realtime = (subway_router.get_latest_subway_data(station) or []) if shows_live else []
    rt_summary: list[dict[str, Any]] = []
    for r in realtime:
        if not isinstance(r, dict):
            continue
        updn = str(r.get("updnLine") or "")
        is_up_rt = "상행" in updn or "내선" in updn
        if want_up and not want_down and not is_up_rt:
            continue
        if want_down and not want_up and is_up_rt:
            continue
        msg = str(r.get("arvlMsg2") or "").strip()
        if not msg:
            continue
        rt_summary.append(
            {
                "direction": updn,
                "trainLine": str(r.get("trainLineNm") or "").strip(),
                "message": msg,
            }
        )
        if len(rt_summary) >= 2:
            break

    after_label = format_hm(after_dt) if after_dt is not None and intent == "next" else None
    before_label = format_hm(before_dt) if before_dt is not None and intent == "next" else None

    card: dict[str, Any] = {
        "type": "subway",
        "stationName": station,
        "dayType": day_type,
        "trainsByDirection": card_trains_by_dir,
    }
    if after_label:
        card["afterTime"] = after_label
    if before_label:
        card["beforeTime"] = before_label
    if rt_summary and after_dt is None:
        card["realtimeArrivals"] = rt_summary
    payload: dict[str, Any] = {
        "station": station,
        "dayType": day_type,
        "upcomingByDirection": trains_by_dir,
    }
    if intent != "next":
        card["intent"] = intent
        payload["intent"] = intent
    elif any(len(items) > 3 for items in by_dir.values()):
        payload["moreTrainsLater"] = True
    if target_date != now.date():
        payload["date"] = f"{target_date.isoformat()}({weekday_korean(target_date.weekday())})"
    if mapped_from_ktx:
        payload["note"] = "천안아산역(KTX)과 연결된 1호선 역은 아산역입니다."
    if rt_summary:
        payload["realtimeArrivals"] = rt_summary

    summary_parts = [
        f"{d} {lst[0]['departureTime']}({lst[0]['destination']})"
        for d, lst in trains_by_dir.items()
        if lst
    ]
    detail = " · ".join(summary_parts[:2]) or f"{station}역 ({day_type}) 조건 일치 없음"
    return ToolExecutionResult(payload=payload, card=card, detail=detail)


# ---------------------------------------------------------------------------
# 4) get_weather
# ---------------------------------------------------------------------------
def _extract_weather_target_time(
    *,
    raw_time: str | None,
    user_message: str,
    target_date: date,
    now: datetime,
) -> tuple[datetime | None, bool]:
    """날씨 질문에서 목표 시각(정확한 시각 또는 오전/오후/저녁 대략 시각)을 추출한다.

    반환: (target_dt, is_exact_clock)
    """
    base_dt = datetime(target_date.year, target_date.month, target_date.day, tzinfo=now.tzinfo)
    if raw_time:
        parsed = parse_korean_clock(base_dt, raw_time, now=now, infer_campus_am_pm=True)
        if parsed is not None:
            return parsed, True

    if user_message:
        constraints = parse_shuttle_constraints(user_message, now)
        for candidate in (constraints.arrive_by, constraints.after_time, constraints.before_time):
            if candidate:
                parsed = parse_korean_clock(base_dt, candidate, now=now, infer_campus_am_pm=True)
                if parsed is not None:
                    return parsed, True
        parsed_msg = parse_korean_clock(base_dt, user_message, now=now, infer_campus_am_pm=True)
        if parsed_msg is not None:
            return parsed_msg, True

        # 구체적 시각이 없으면 시간대 키워드(오전/오후/저녁/밤)를 대표 시각으로 매핑
        if re.search(r"밤|야간", user_message):
            return datetime(target_date.year, target_date.month, target_date.day, 21, 0, tzinfo=now.tzinfo), False
        if re.search(r"저녁|퇴근|하교", user_message):
            return datetime(target_date.year, target_date.month, target_date.day, 18, 0, tzinfo=now.tzinfo), False
        if re.search(r"오후|낮|점심", user_message):
            return datetime(target_date.year, target_date.month, target_date.day, 15, 0, tzinfo=now.tzinfo), False
        if re.search(r"오전|아침|등교", user_message):
            return datetime(target_date.year, target_date.month, target_date.day, 9, 0, tzinfo=now.tzinfo), False

    return None, False


def _select_weather_hourly_slots(
    *,
    hourly: list[Any],
    target_date: date,
    target_dt: datetime | None,
    now: datetime,
) -> tuple[list[Any], Any | None]:
    """48시간 예보에서 질문 시점에 맞는 핵심 4~5개 시간대만 선별한다."""
    if not hourly:
        return [], None

    hourly_kst = [(h.time.astimezone(KST), h) for h in hourly]

    if target_dt is not None:
        # 목표 시각과 가장 가까운 슬롯을 찾고 전후 4시간 창을 반환한다.
        best_idx = min(
            range(len(hourly_kst)),
            key=lambda i: abs((hourly_kst[i][0] - target_dt).total_seconds()),
        )
        diff_min = abs((hourly_kst[best_idx][0] - target_dt).total_seconds()) / 60.0
        if diff_min <= 90:
            start = max(0, best_idx - 1)
            end = min(len(hourly_kst), start + 4)
            start = max(0, end - 4)
            return [hourly_kst[i][1] for i in range(start, end)], hourly_kst[best_idx][1]
        return [], None

    # 특정 시각 미지정: 해당 날짜의 남은 시간대를 대표 시각(3시간 간격) + 강수 피크 포함해 최대 5개 선별
    same_day = [(dt, h) for dt, h in hourly_kst if dt.date() == target_date]
    if not same_day:
        return [], None

    anchor_hours = {9, 12, 15, 18, 21}
    selected_indices: list[int] = [0]  # 가장 가까운 1시간은 항상 포함
    for i, (dt, _) in enumerate(same_day):
        if i != 0 and dt.hour in anchor_hours:
            selected_indices.append(i)

    # 대표 시각이 적으면(늦은 밤 등) 앞에서부터 4개 채움
    if len(selected_indices) < 4:
        for i in range(len(same_day)):
            if i not in selected_indices:
                selected_indices.append(i)
            if len(selected_indices) >= 4:
                break

    # 해당 날짜 중 강수확률이 가장 높은 시간대(>= 40%)가 빠졌으면 꼭 포함
    rain_peak_idx = max(
        range(len(same_day)),
        key=lambda i: int(same_day[i][1].precipitation_probability or 0),
    )
    if (
        int(same_day[rain_peak_idx][1].precipitation_probability or 0) >= 40
        and rain_peak_idx not in selected_indices
    ):
        selected_indices.append(rain_peak_idx)

    selected_indices = sorted(set(selected_indices))[:5]
    return [same_day[i][1] for i in selected_indices], None


def run_get_weather(
    *,
    db: Session,
    args: dict[str, Any],
    default_campus: str,
    user_message: str = "",
    now: datetime,
) -> ToolExecutionResult:
    raw_campus = (args.get("campus") or "").strip()
    campus = "천안" if ("천안" in raw_campus or "천캠" in raw_campus) else (
        "아산" if ("아산" in raw_campus or "아캠" in raw_campus) else default_campus
    )
    campus_code = "cheonan" if campus == "천안" else "asan"

    if not is_weather_enabled(db):
        return ToolExecutionResult(
            payload={"campus": campus, "available": False, "reason": "날씨 기능이 비활성화되어 있습니다."},
            detail="날씨 비활성",
        )

    raw_forecast = build_forecast_view(get_weather_state(), campus_code, now)
    forecast = (
        raw_forecast
        if isinstance(raw_forecast, WeatherForecastResponse)
        else WeatherForecastResponse.model_validate(raw_forecast)
    )
    if not forecast.available or forecast.current is None:
        return ToolExecutionResult(
            payload={"campus": campus, "available": False},
            detail="날씨 정보 없음",
        )

    raw_date = (args.get("date") or "").strip() or None
    parsed_arg_date = resolve_korean_date(raw_date, now) if raw_date else None
    parsed_msg_date = resolve_korean_date(user_message, now) if user_message else None
    target_date = (
        parsed_arg_date.target_date
        if parsed_arg_date is not None
        else (parsed_msg_date.target_date if parsed_msg_date is not None else now.date())
    )
    raw_time = (args.get("time") or "").strip() or None
    target_dt, _ = _extract_weather_target_time(
        raw_time=raw_time,
        user_message=user_message,
        target_date=target_date,
        now=now,
    )

    selected_hourly, matched_target_hour = _select_weather_hourly_slots(
        hourly=forecast.hourly,
        target_date=target_date,
        target_dt=target_dt,
        now=now,
    )

    # 7일 예보 중 오늘~모레 3일 + 요청 날짜가 3일 이후면 그 날짜도 반드시 포함
    selected_daily = list(forecast.daily[:3])
    if target_date not in {d.date for d in selected_daily}:
        matched_day = next((d for d in forecast.daily if d.date == target_date), None)
        if matched_day is not None:
            selected_daily.append(matched_day)

    cur = forecast.current
    today = forecast.daily[0] if forecast.daily else None
    target_daily = next((d for d in forecast.daily if d.date == target_date), today)
    next_hour = forecast.hourly[0] if forecast.hourly else None

    _cond_ko = {
        "clear": "맑음",
        "partly_cloudy": "구름많음",
        "cloudy": "흐림",
        "rain": "비",
        "sleet": "비/눈",
        "snow": "눈",
        "shower": "소나기",
    }

    card_hourly = []
    for h in selected_hourly:
        h_kst = h.time.astimezone(KST)
        card_hourly.append(
            {
                "time": format_hm(h_kst),
                "temperature": h.temperature,
                "condition": h.condition,
                "isDay": h.is_day,
                "rainProbability": h.precipitation_probability,
                "isTarget": matched_target_hour is not None and h.time == matched_target_hour.time,
            }
        )

    if matched_target_hour is not None:
        mh_kst = matched_target_hour.time.astimezone(KST)
        day_prefix = (
            "오늘"
            if mh_kst.date() == now.date()
            else ("내일" if (mh_kst.date() - now.date()).days == 1 else f"{mh_kst.month}/{mh_kst.day}")
        )
        card = {
            "type": "weather",
            "campus": campus,
            "targetLabel": f"{day_prefix} {format_hm(mh_kst)} 예보",
            "temperature": matched_target_hour.temperature,
            "condition": matched_target_hour.condition,
            "isDay": matched_target_hour.is_day,
            "minTemp": target_daily.min_temperature if target_daily else None,
            "maxTemp": target_daily.max_temperature if target_daily else None,
            "humidity": None,
            "windSpeed": None,
            "rainProbability": matched_target_hour.precipitation_probability,
            "hourlyItems": card_hourly,
        }
    elif target_date != now.date() and target_daily is not None:
        am_rain = target_daily.am_precipitation_probability
        pm_rain = target_daily.pm_precipitation_probability
        am_cond_ko = _cond_ko.get(target_daily.am_condition, target_daily.am_condition)
        pm_cond_ko = _cond_ko.get(target_daily.pm_condition, target_daily.pm_condition)
        max_rain = max([p for p in (am_rain, pm_rain) if p is not None], default=None)
        summary_parts = [
            f"오전 {am_cond_ko}" + (f" {am_rain}%" if am_rain is not None else ""),
            f"오후 {pm_cond_ko}" + (f" {pm_rain}%" if pm_rain is not None else ""),
        ]
        card = {
            "type": "weather",
            "campus": campus,
            "targetLabel": f"{format_date_label(target_date, now)} 예보",
            "temperature": None,
            "condition": target_daily.pm_condition,
            "isDay": True,
            "minTemp": target_daily.min_temperature,
            "maxTemp": target_daily.max_temperature,
            "humidity": None,
            "windSpeed": None,
            "rainProbability": max_rain,
            "message": " · ".join(summary_parts),
            "hourlyItems": card_hourly,
        }
    else:
        card = {
            "type": "weather",
            "campus": campus,
            "targetLabel": None,
            "temperature": cur.temperature,
            "condition": cur.condition,
            "isDay": cur.is_day,
            "minTemp": today.min_temperature if today else None,
            "maxTemp": today.max_temperature if today else None,
            "humidity": cur.humidity,
            "windSpeed": cur.wind_speed,
            "rainProbability": next_hour.precipitation_probability if next_hour else None,
            "hourlyItems": card_hourly,
        }

    def _fmt_hour(h: Any) -> dict[str, Any]:
        h_kst = h.time.astimezone(KST)
        time_label = (
            format_hm(h_kst)
            if h_kst.date() == now.date()
            else f"{h_kst.strftime('%m-%d')} {format_hm(h_kst)}"
        )
        return {
            "time": time_label,
            "temp": h.temperature,
            "cond": h.condition,
            "rainProb": h.precipitation_probability,
        }

    hourly_items = [_fmt_hour(h) for h in selected_hourly]
    daily_items = [
        {
            "date": f"{d.date.strftime('%m-%d')}({weekday_korean(d.date.weekday())})",
            "min": d.min_temperature,
            "max": d.max_temperature,
            "am": d.am_condition,
            "pm": d.pm_condition,
            "amRain": d.am_precipitation_probability,
            "pmRain": d.pm_precipitation_probability,
        }
        for d in selected_daily
    ]

    payload: dict[str, Any] = {
        "campus": campus,
        "available": True,
        "targetDate": f"{target_date.isoformat()}({weekday_korean(target_date.weekday())})",
        "current": {
            "tempC": cur.temperature,
            "cond": cur.condition,
            "humidity": cur.humidity,
            "windMs": cur.wind_speed,
        },
        "hourly": hourly_items,
        "daily": daily_items,
    }
    if matched_target_hour is not None:
        payload["targetHour"] = _fmt_hour(matched_target_hour)

    if matched_target_hour is not None:
        mh_kst = matched_target_hour.time.astimezone(KST)
        detail = (
            f"{campus}캠퍼스 · {format_hm(mh_kst)} {matched_target_hour.temperature}°C "
            f"{matched_target_hour.condition} (강수 {matched_target_hour.precipitation_probability or 0}%)"
        )
    else:
        detail = f"{campus}캠퍼스 · {cur.temperature}°C {cur.condition}"
    return ToolExecutionResult(payload=payload, card=card, detail=detail)


# ---------------------------------------------------------------------------
# 5) get_notices
# ---------------------------------------------------------------------------
def run_get_notices(
    *,
    db: Session,
    args: dict[str, Any],
    now: datetime,
) -> ToolExecutionResult:
    try:
        limit = max(1, min(5, int(args.get("limit") or 3)))
    except (TypeError, ValueError):
        limit = 3
    keyword = (args.get("keyword") or "").strip()

    notices = (
        db.query(Notice)
        .order_by(Notice.is_pinned.desc(), Notice.created_at.desc())
        .limit(30)
        .all()
    )
    if keyword:
        q = keyword.lower()
        notices = [
            n for n in notices if q in (n.title or "").lower() or q in (n.content or "").lower()
        ]
    sliced = notices[:limit]

    # 활성 긴급 공지도 함께 조회 (키워드가 없을 때)
    emergencies: list[dict[str, Any]] = []
    card_emergencies: list[dict[str, Any]] = []
    if not keyword:
        now_naive = now.astimezone(KST).replace(tzinfo=None)
        active_em = (
            db.query(EmergencyNotice)
            .filter(EmergencyNotice.end_at >= now_naive)
            .order_by(EmergencyNotice.created_at.desc())
            .limit(2)
            .all()
        )
        for em in active_em:
            cat_val = str(em.category.value if hasattr(em.category, "value") else em.category)
            emergencies.append(
                {
                    "title": em.title,
                    "category": cat_val,
                    "preview": (em.content or "")[:60],
                }
            )
            card_emergencies.append(
                {
                    "id": em.id,
                    "category": cat_val,
                    "title": em.title,
                    "content": em.content or "",
                    "createdAt": em.created_at.isoformat() if em.created_at else now.isoformat(),
                    "endAt": em.end_at.isoformat() if em.end_at else now.isoformat(),
                }
            )

    if not sliced and not emergencies:
        return ToolExecutionResult(
            payload={"available": False, "keyword": keyword or None, "notices": []},
            detail="일치하는 공지 없음",
        )

    card_notices = [
        {
            "id": n.id,
            "title": n.title,
            "content": n.content,
            "noticeType": str(n.notice_type.value if hasattr(n.notice_type, "value") else n.notice_type),
            "isPinned": bool(n.is_pinned),
            "createdAt": n.created_at.isoformat() if n.created_at else None,
        }
        for n in sliced
    ]
    # 토큰 절감을 위해 LLM에는 60자 미리보기만 전달 (전문은 card에 포함)
    llm_notices = [
        {
            "title": n.title,
            "type": str(n.notice_type.value if hasattr(n.notice_type, "value") else n.notice_type),
            "date": n.created_at.strftime("%Y-%m-%d") if n.created_at else "",
            "preview": ((n.content or "")[:60] + "…") if len(n.content or "") > 60 else (n.content or ""),
        }
        for n in sliced
    ]
    card = (
        {
            "type": "notices",
            "keyword": keyword or None,
            "notices": card_notices,
            "emergencyNotices": card_emergencies,
        }
        if (card_notices or card_emergencies)
        else None
    )
    payload: dict[str, Any] = {
        "available": True,
        "notices": llm_notices,
    }
    if keyword:
        payload["keyword"] = keyword
    if emergencies:
        payload["emergencyNotices"] = emergencies
    detail = f"{len(sliced)}건 확인"
    return ToolExecutionResult(payload=payload, card=card, detail=detail)


# ---------------------------------------------------------------------------
# 6) get_campus_guide (셔틀 정류장 위치 카드 + DB 관리형 FAQ/학사일정)
# ---------------------------------------------------------------------------
_GUIDE_STATION_INTENT_RE = re.compile(
    r"정류장|정거장|타는\s*곳|탑승\s*위치|승차\s*장소|승차\s*위치|어디서\s*타|어디에\s*서|어디\s*서\s*타|위치\s*알려"
)
_TRANSFER_RE = re.compile(r"환승|갈아\s*[타탈탔]")
_TRAIN_RE = re.compile(r"지하철|전철|열차|기차|1호선|ktx|srt|역", re.IGNORECASE)
# "버스"라고만 하면 셔틀인지 시내버스인지 알 수 없다.
_KNOWN_BUS_RE = re.compile(r"셔틀|시내\s*버스|통학|순환|\d+\s*번")
_ACADEMIC_DATE_RE = re.compile(
    r"(?:개강|종강|학사\s*일정).*(?:언제|며칠|몇\s*일|날짜|일정)|(?:언제|며칠).*(?:개강|종강)"
)
_GUIDE_ALL_STATIONS_RE = re.compile(r"모든|전체|전부|다\s*알려|목록|리스트")
_GUIDE_STOP_WORDS = {
    "셔틀", "셔틀버스", "버스", "알려줘", "알려", "뭐야", "뭔가요", "어때", "어떻게", "언제",
    "있어", "있나요", "인가요", "인지", "해줘", "궁금", "대한", "관련", "호서대", "호서대학교",
    "호통", "질문", "정보", "안내",
}
_GUIDE_CATEGORY_LABELS: dict[str, str] = {
    "shuttle_fare": "셔틀 요금",
    "boarding_rules": "탑승 조건",
    "academic_calendar": "학사일정",
    "shuttle_policy": "셔틀 운영",
    "city_bus_guide": "시내버스",
    "transfer_guide": "환승·이동",
    "app_guide": "앱 안내",
}


_PREFERRED_STATION_ORDER: tuple[str, ...] = (
    "아산캠퍼스",
    "천안캠퍼스",
    "천안아산역",
    "천안역",
    "천안터미널",
    "온양온천역",
    "배방역",
)
_FAQ_TOPICS = {
    "shuttle_fare",
    "boarding_rules",
    "academic_calendar",
    "shuttle_policy",
    "city_bus_guide",
    "transfer_guide",
    "app_guide",
    LOST_CONTACT_TOPIC,
}


def _dedupe_logical_stations(rows: list[ShuttleStation]) -> list[ShuttleStation]:
    """[출발]/[하차] 등으로 나뉜 동일 논리 정류장은 설명/이미지가 있는 레코드 우선으로 1개씩 정리하고,
    주요 거점 정류장이 상단 5곳에 먼저 노출되도록 정렬한다."""
    grouped: dict[str, ShuttleStation] = {}
    for row in rows:
        key = normalize_place(_logical_shuttle_name(row.name))
        if not key:
            continue
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = row
            continue
        cur_score = (2 if (row.description or "").strip() else 0) + (
            1 if (row.image_url or "").strip() else 0
        ) + (1 if "출발" in (row.name or "") else 0)
        ex_score = (2 if (existing.description or "").strip() else 0) + (
            1 if (existing.image_url or "").strip() else 0
        ) + (1 if "출발" in (existing.name or "") else 0)
        if cur_score > ex_score:
            grouped[key] = row

    def _station_rank(s: ShuttleStation) -> tuple[int, int]:
        logical_name = _logical_shuttle_name(s.name)
        for idx, pref in enumerate(_PREFERRED_STATION_ORDER):
            if pref in logical_name:
                return (idx, s.id)
        return (len(_PREFERRED_STATION_ORDER), s.id)

    return sorted(grouped.values(), key=_station_rank)


def _station_match_score(station_name: str, query: str) -> int:
    q_norm = normalize_place(query)
    if not q_norm:
        return 0
    aliases = [q_norm]
    for alias, targets in _SHUTTLE_ALIASES.items():
        if q_norm == alias or alias in q_norm:
            aliases.extend(normalize_place(t) for t in targets)

    logical_raw = _logical_shuttle_name(station_name)
    s_norm = normalize_place(logical_raw)
    s_base = normalize_place(re.sub(r"\([^)]*\)", "", logical_raw))
    query_tokens = [
        tok
        for tok in re.findall(r"[가-힣a-zA-Z0-9]+", (query or "").lower())
        if len(tok) >= 2
        and tok not in _GUIDE_STOP_WORDS
        and tok not in {"정류장", "정거장", "위치", "어디서", "어디", "타는", "승차", "탑승"}
    ]

    best = 0
    for idx, a_norm in enumerate(aliases):
        if not a_norm:
            continue
        if s_norm == a_norm or (s_base and s_base == a_norm):
            return 100 if idx == 0 else 90
        if a_norm in s_norm or (s_base and a_norm in s_base):
            best = max(best, 80 if idx == 0 else 70)
        elif (s_base and len(s_base) >= 2 and s_base in a_norm) or (
            len(s_norm) >= 2 and s_norm in a_norm
        ):
            best = max(best, 72 if idx == 0 else 65)

    for tok in query_tokens:
        t_norm = normalize_place(tok)
        if len(t_norm) < 2:
            continue
        if t_norm == s_base or t_norm == s_norm:
            best = max(best, 90)
        elif t_norm in s_norm or (s_base and s_base in t_norm):
            best = max(best, 75)
    return best


def run_get_campus_guide(
    *,
    db: Session,
    args: dict[str, Any],
    user_message: str = "",
    now: datetime | None = None,
) -> ToolExecutionResult:
    topic = (args.get("topic") or "").strip()
    query = (args.get("query") or "").strip()
    raw_station = (args.get("stationName") or "").strip()
    combined_text = " ".join(part for part in (user_message, query, raw_station) if part).strip()

    # 모델이 topic을 빠뜨려도 개강·종강 날짜 질문은 학사일정 안내로만 답한다.
    if topic != "shuttle_stations" and _ACADEMIC_DATE_RE.search(user_message):
        topic = "academic_calendar"
    # 수도권 통학버스는 셔틀과 요금·탑승 방법이 다르므로 셔틀 요금·탑승 안내로 답하지 않는다.
    asks_commuter_bus = "통학" in user_message and "셔틀" not in user_message
    if asks_commuter_bus and topic in {"shuttle_fare", "boarding_rules"}:
        topic = "shuttle_policy"

    # topic이 FAQ 카테고리면 원문에 '정류장'이 섞인 복합 질문이어도 FAQ 분기를 유지한다.
    wants_stations = topic == "shuttle_stations" or (
        topic not in _FAQ_TOPICS
        and (bool(raw_station) or bool(_GUIDE_STATION_INTENT_RE.search(combined_text)))
    )

    if wants_stations:
        rows = (
            db.query(ShuttleStation)
            .filter(ShuttleStation.is_active.is_(True))
            .order_by(ShuttleStation.id.asc())
            .all()
        )
        logical = _dedupe_logical_stations(rows)
        if not logical:
            return ToolExecutionResult(
                payload={"mode": "shuttle_stations", "matched": False, "stations": []},
                detail="등록된 셔틀 정류장 없음",
            )

        wants_all = bool(_GUIDE_ALL_STATIONS_RE.search(combined_text)) and not raw_station
        matched_stations: list[ShuttleStation] = []
        matched_query: str | None = None

        if not wants_all:
            search_target = raw_station or query or user_message
            scored = [
                (_station_match_score(s.name, search_target), s)
                for s in logical
            ]
            scored = [(score, s) for score, s in scored if score >= 65]
            scored.sort(key=lambda item: (-item[0], item[1].id))
            if scored:
                top_score = scored[0][0]
                matched_stations = [
                    s for score, s in scored if score >= max(70, top_score - 15)
                ][:2]
                matched_query = raw_station or _logical_shuttle_name(matched_stations[0].name)
            elif raw_station:
                return ToolExecutionResult(
                    payload={
                        "mode": "shuttle_stations",
                        "matched": False,
                        "requestedStation": raw_station,
                        "availableStations": [_logical_shuttle_name(s.name) for s in logical[:15]],
                    },
                    detail=f"{raw_station} 정류장 미일치",
                )

        selected = matched_stations if matched_stations else logical
        card_stations = [
            {
                "id": s.id,
                "name": _logical_shuttle_name(s.name),
                "description": (s.description or "").strip() or None,
                "imageUrl": (s.image_url or "").strip() or None,
                "latitude": s.latitude,
                "longitude": s.longitude,
            }
            for s in selected
        ]
        card = {
            "type": "shuttle_stations",
            "query": matched_query,
            "totalCount": len(card_stations),
            "stations": card_stations,
        }
        if matched_stations:
            llm_stations = [
                {
                    "name": s["name"],
                    "description": s["description"] or "상세 위치는 카드에서 지도와 함께 확인하세요.",
                }
                for s in card_stations
            ]
            payload: dict[str, Any] = {
                "mode": "shuttle_stations",
                "matched": True,
                "scope": "single",
                "count": len(llm_stations),
                "stations": llm_stations,
            }
            detail = f"{card_stations[0]['name']} 위치 확인"
        else:
            payload = {
                "mode": "shuttle_stations",
                "matched": True,
                "scope": "all",
                "count": len(card_stations),
                "stationNames": [s["name"] for s in card_stations],
                "note": "각 정류장의 상세 탑승 위치·사진·지도는 카드에서 확인할 수 있습니다.",
            }
            detail = f"셔틀 정류장 {len(card_stations)}곳 확인"
        return ToolExecutionResult(payload=payload, card=card, detail=detail)

    # FAQ / 학사일정 / 이용안내 분기 (카드 없음 — 텍스트 답변만 제공)
    active_guides = load_active_guides(db, (now or datetime.now(KST)).astimezone(KST).date())
    if asks_commuter_bus:
        active_guides = [g for g in active_guides if g.category not in {"shuttle_fare", "boarding_rules"}]
    top_guides, best_guides = find_guides(active_guides, text=f"{user_message} {query}", topic=topic)
    # 전철을 말하지 않은 환승 질문이면 시내버스끼리의 환승 안내를 맨 앞에 둔다.
    if topic == "transfer_guide" and _TRANSFER_RE.search(user_message) and not (
        _TRAIN_RE.search(user_message) or "셔틀" in user_message
    ):
        bus_transfer = [g for g in active_guides if g.category == "city_bus_guide" and "환승" in g.title]
        top_guides = (bus_transfer + [g for g in top_guides if g not in bus_transfer])[:MAX_GUIDE_CANDIDATES]
        best_guides = bus_transfer or best_guides

    if not top_guides:
        return ToolExecutionResult(
            payload={
                "mode": "faq",
                "matched": False,
                "topic": topic or None,
                "reason": "해당 안내 정보는 아직 등록되지 않았습니다.",
            },
            detail="등록된 안내 정보 없음",
        )

    llm_guides = [
        {
            "category": _GUIDE_CATEGORY_LABELS.get(g.category, g.category),
            "title": g.title,
            "content": g.content,
        }
        for g in top_guides
    ]
    detail = best_guides[0].title + (f" 외 {len(top_guides) - 1}건" if len(top_guides) > 1 else "")
    faq_payload: dict[str, Any] = {"mode": "faq", "matched": True, "guides": llm_guides}
    if topic == LOST_CONTACT_TOPIC and "버스" in user_message and not _KNOWN_BUS_RE.search(user_message):
        faq_payload["note"] = "셔틀인지 시내버스인지 말하지 않았으므로 두 경우의 문의처를 모두 알려줄 것."
    return ToolExecutionResult(
        payload=faq_payload,
        card=None,
        detail=detail,
        guides=top_guides,
        best_guides=best_guides,
    )


# ---------------------------------------------------------------------------
# 시각·정류장 교차 검증기 (환각 방어)
# ---------------------------------------------------------------------------
def extract_clock_candidates(text: str) -> list[tuple[str, set[str]]]:
    out: list[tuple[str, set[str]]] = []
    for m in CLOCK_PATTERN.finditer(text):
        period = m.group(1)
        hour: int | None = None
        minute = 0
        if m.group(2) and m.group(3):
            hour, minute = int(m.group(2)), int(m.group(3))
        elif m.group(4):
            hour = int(m.group(4))
            minute = 30 if m.group(5) == "반" else (int(m.group(6)) if m.group(6) else 0)
        elif m.group(7):
            hour = KOREAN_HOUR_WORD_MAP.get(m.group(7))
            minute = 30 if m.group(8) == "반" else (int(m.group(9)) if m.group(9) else 0)
        if hour is None or not (0 <= hour <= 23 and 0 <= minute <= 59):
            continue
        cands: set[str] = set()
        if period in ("오후", "저녁", "밤", "낮"):
            h = hour + 12 if hour < 12 else hour
            cands.add(f"{h:02d}:{minute:02d}")
        elif period in ("오전", "아침", "새벽"):
            h = 0 if hour == 12 else hour
            cands.add(f"{h:02d}:{minute:02d}")
        elif hour >= 12 or hour == 0:
            cands.add(f"{hour:02d}:{minute:02d}")
        else:
            cands.add(f"{hour:02d}:{minute:02d}")
            cands.add(f"{hour + 12:02d}:{minute:02d}")
        out.append((m.group(0), cands))
    return out


def _format_grounded_card_answer(card: dict[str, Any]) -> str:
    ctype = card.get("type")
    label = str(card.get("dateLabel") or "")
    day = "" if label.startswith("오늘") or not label else f"{label} "
    turn = {"first": "첫", "last": "마지막"}.get(str(card.get("intent")), "다음")
    if ctype == "shuttle_journey":
        journeys = card.get("journeys") or []
        origin, dest = card.get("origin", ""), card.get("destination", "")
        if not journeys:
            last = card.get("lastDeparture")
            return (
                f"{day}{origin}에서 {dest} 가는 조건에 맞는 셔틀이 없어요. (막차 {last})"
                if last
                else f"{day}{origin}에서 {dest} 방면 셔틀 운행이 없어요."
            )
        first = journeys[0]
        return f"{day}{origin}에서 {dest} 가는 {turn} 셔틀은 {first['departureTime']} 출발({first['arrivalTime']} 도착)이에요."

    if ctype == "shuttle_departures":
        deps = card.get("departures") or []
        campus = card.get("campus", "")
        if not deps:
            last = card.get("lastDeparture")
            return f"{day}{campus}캠퍼스 조건에 맞는 셔틀이 없어요." + (f" (막차 {last})" if last else "")
        first = deps[0]
        return f"{day}{campus}캠퍼스 {turn} 셔틀은 {first['departureTime']}({first['routeName']})이에요."

    if ctype == "city_bus":
        if card.get("locationMode"):
            live = card.get("livePositions") or []
            ref = card.get("referenceStopName") or card.get("departureOrigin") or ""
            if not live:
                return f"현재 {ref} 정류장으로 접근 중인 실시간 버스가 없어요."
            first = live[0]
            return f"지금 {ref}에 가장 가까운 버스는 {first['routeName']}번이고, 현재 {first['currentStation']}({first['statusLabel']})에 있어요."
        deps = card.get("departures") or []
        if not deps:
            last = card.get("lastDeparture")
            return "조건에 맞는 시내버스가 없어요." + (f" (막차 {last})" if last else "")
        first = deps[0]
        return f"{turn} 시내버스는 {first['routeName']}번 {first['departureTime']} 출발이에요."

    return ""


# 운행이 없거나 끝났다고 말하는 표현. 맞는 답을 바꾸지 않도록 부정형을 폭넓게 인정한다.
_NO_SERVICE_PATTERN = re.compile(
    r"없|않|못|끝|종료|마감|지났|미운행|운휴|휴무|불가|어렵|쉬어요|쉬는|운행\s*안|안\s*(?:다녀|다닙|다니|운행|와|해|보)"
)
_STOP_COUNT_PATTERN = re.compile(r"(\d{1,2})\s*정(?:거장|류장)")


def clocks_in_results(results: Iterable[ToolExecutionResult]) -> set[str]:
    """조회 결과에 나온 모든 시각."""
    source = json.dumps([[r.payload, r.card] for r in results], ensure_ascii=False, default=str)
    return {clock for _, clocks in extract_clock_candidates(source) for clock in clocks}


def _live_bus_mismatch(text: str, live: list[dict[str, Any]]) -> str | None:
    if not live:
        return None if _NO_SERVICE_PATTERN.search(text) or "기점" in text else "실시간 버스 없음 결과를 잘못 말함"
    first = live[0]
    if first["routeName"] not in text or first["currentStation"] not in text:
        return f"핵심 실시간 버스({first['routeName']} · {first['currentStation']}) 누락"
    stops = {bus["stopsUntilTarget"] for bus in live if bus.get("stopsUntilTarget") is not None}
    for match in _STOP_COUNT_PATTERN.finditer(text):
        if stops and int(match.group(1)) not in stops:
            return f"남은 정거장 수({match.group(0)}) 불일치"
    if (first.get("stopsUntilTarget") or 0) > 1 and re.search(r"다음\s*정류장", text):
        return "남은 정거장 수(다음 정류장) 불일치"
    return None


def verify_answer_against_cards(
    model_text: str,
    cards: list[dict[str, Any]],
    other_results: Iterable[ToolExecutionResult] = (),
    *,
    needs_departure: bool = True,
) -> tuple[str, bool, str | None]:
    """단일 교통 카드(셔틀·시내버스)와 답변의 시각·실시간 위치를 대조해 다르면 카드 내용으로 바꾼다.

    앱은 서버 답을 다시 검사하지 않으므로 여기서 모두 확인한다.
    [other_results]는 안내처럼 카드 없이 함께 조회한 결과다. 거기 나온 시각은 지어낸 것이 아니다.
    [needs_departure]가 False면 걸리는 시간처럼 출발 시각을 묻지 않은 질문이라 시각을 말하지 않아도 된다.
    """
    if len(cards) != 1:
        return model_text, False, None
    card = cards[0]
    ctype = card.get("type")
    if ctype not in ("shuttle_journey", "shuttle_departures", "city_bus"):
        return model_text, False, None

    rides = card.get("journeys" if ctype == "shuttle_journey" else "departures") or []
    allowed = {ride[key] for ride in rides for key in ("departureTime", "arrivalTime") if ride.get(key)}
    allowed |= {card[key] for key in ("afterTime", "arriveBy") if card.get(key)}
    if not rides and card.get("lastDeparture"):
        allowed.add(card["lastDeparture"])
    allowed |= clocks_in_results(other_results)

    clocks = extract_clock_candidates(model_text)
    reason = next((f"조회 결과에 없는 시각({raw})" for raw, cands in clocks if not cands & allowed), None)
    if reason is None:
        if card.get("locationMode"):
            reason = _live_bus_mismatch(model_text, card.get("livePositions") or [])
        elif not rides:
            reason = None if _NO_SERVICE_PATTERN.search(model_text) else "운행 없음 결과를 잘못 말함"
        elif needs_departure and not any(rides[0]["departureTime"] in cands for _, cands in clocks):
            reason = f"핵심 출발 시각({rides[0]['departureTime']}) 누락"
    if reason is None:
        return model_text, False, None
    return _format_grounded_card_answer(card), True, reason


# ---------------------------------------------------------------------------
# 안내(FAQ) 답변 검증기: 안내에 없는 금액·전화번호·소요 시간을 막는다
# ---------------------------------------------------------------------------
NO_GUIDE_ANSWER = "아직 등록된 안내가 없어서 정확히 답하기 어려워요."

_WON_PATTERN = re.compile(r"(\d[\d,]*)\s*원")
_PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:0\d{1,2}[-.\s)]*\d{3,4}[-.\s]*\d{4}|1[568]\d{2}[-.\s]*\d{4})(?!\d)"
)
_CLOCK_MINUTE_PATTERN = re.compile(r"\d{1,2}\s*시\s*\d{1,2}\s*분")
_DURATION_PATTERN = re.compile(r"(?:(\d+)\s*시간\s*)?(\d+)\s*분|(\d+)\s*시간")
_MULTIPLE_FARE_PATTERN = re.compile(r"왕복|\d|두\s|세\s|네\s|둘|셋|넷|명|번|합|총")


def _won_amounts(text: str) -> set[int]:
    return {int(digits) for m in _WON_PATTERN.findall(text) if (digits := m.replace(",", ""))}


def _phone_numbers(text: str) -> set[str]:
    return {re.sub(r"\D", "", m) for m in _PHONE_PATTERN.findall(text)}


def _duration_minutes(text: str) -> set[int]:
    text = _CLOCK_MINUTE_PATTERN.sub(" ", text)
    return {
        int(only_hours) * 60 if only_hours else int(hours or 0) * 60 + int(minutes)
        for hours, minutes, only_hours in _DURATION_PATTERN.findall(text)
    }


def format_guides_answer(guides: list[Guide]) -> str:
    return "\n\n".join(g.content for g in guides) or NO_GUIDE_ANSWER


def verify_answer_against_guides(
    model_text: str,
    guides: list[Guide],
    *,
    best_guides: list[Guide] | None = None,
    question: str = "",
    context_text: str = "",
) -> tuple[str, bool, str | None]:
    """안내 본문이나 대화([context_text])에 없는 금액·전화번호·소요 시간이 있으면 가장 잘 맞는 안내 본문으로 바꾼다.

    왕복·여러 명 요금(배수)과 소요 시간 비교(합·차)는 안내에서 계산할 수 있는 값이라 허용한다.
    """
    source = "\n".join([question, context_text, *(f"{g.title}\n{g.content}" for g in guides)])

    fares = _won_amounts(source)
    allowed_won = set(fares)
    if _MULTIPLE_FARE_PATTERN.search(question):
        allowed_won |= {fare * n for fare in fares for n in range(2, 11)}
        allowed_won |= {a + b for a in fares for b in fares}
    durations = _duration_minutes(source)
    allowed_minutes = durations | {abs(a - b) for a in durations for b in durations}
    allowed_minutes |= {a + b for a in durations for b in durations}

    for label, found, allowed in (
        ("금액", _won_amounts(model_text), allowed_won),
        ("전화번호", _phone_numbers(model_text), _phone_numbers(source)),
        ("소요 시간(분)", _duration_minutes(model_text), allowed_minutes),
    ):
        unknown = found - allowed
        if unknown:
            values = ", ".join(str(v) for v in sorted(unknown))
            return format_guides_answer(best_guides or guides), True, f"안내에 없는 {label}({values})"
    return model_text, False, None
