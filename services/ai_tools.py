from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy.orm import Session

from models.city_bus import CityBusRoute
from models.emergency_notice import EmergencyNotice
from models.notice import Notice
from models.shuttle import ShuttleRoute, ShuttleStation
from models.subway_schedule import SubwaySchedule
from routers import bus as bus_router
from routers import shuttle as shuttle_router
from routers import subway as subway_router
from services.ai_time_parser import (
    KOREAN_HOUR_WORD_MAP,
    format_date_label,
    format_hm,
    normalize_place,
    parse_korean_clock,
    parse_shuttle_constraints,
    resolve_korean_date,
)
from services.app_settings import is_weather_enabled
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

    after_str = (
        constraints.after_time
        if constraints.after_time and (arg_after is None or constraints.offset_minutes is not None)
        else arg_after
    )
    arrive_str = (
        constraints.arrive_by
        if constraints.arrive_by and (arg_arrive is None or constraints.buffer_minutes is not None)
        else arg_arrive
    )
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

    if dest_input:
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
        dest_match = _match_shuttle_station(reachable_pairs, dest_input)
        if dest_match is None:
            dest_names = [name for _, name in reachable_pairs[:5]]
            chips = [
                {"label": n, "prompt": f"{origin_name}에서 {n} 가는 셔틀 알려줘"}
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
            filtered = [
                item
                for item in parsed
                if (item[1] >= after_dt if after_dt else (not is_today or item[1] > now))
                and (before_dt is None or item[1] <= before_dt)
            ]

        def _to_item(item: tuple[dict[str, Any], datetime, datetime | None]) -> dict[str, Any]:
            j, dep, arr = item
            out: dict[str, Any] = {
                "routeName": j.get("route_name", ""),
                "departureTime": format_hm(dep),
                "arrivalTime": format_hm(arr) if arr else str(j.get("destination_arrival_time", ""))[:5],
                "durationMinutes": int(j.get("duration_minutes") or 0),
            }
            if is_today:
                ml = _minutes_left(dep, now)
                if ml is not None:
                    out["minutesLeft"] = ml
            return out

        limit = 1 if intent in ("first", "last") else 4
        card_items = [_to_item(x) for x in filtered[:limit]]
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
        if card_items:
            payload["selected"] = card_items[0]
        elif last_dep:
            payload["lastDeparture"] = last_dep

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

    dep_items = []
    for rname, dep in filtered_deps[:5]:
        entry: dict[str, Any] = {"departureTime": format_hm(dep), "routeName": rname}
        if is_today:
            ml = _minutes_left(dep, now)
            if ml is not None:
                entry["minutesLeft"] = ml
        dep_items.append(entry)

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
    payload = {
        "campus": campus,
        "date": effective_date.isoformat(),
        "dateLabel": date_label,
        "scheduleType": sched_type_name,
        "intent": intent,
        "matchingCount": len(filtered_deps),
        "upcoming": dep_items[:4],
    }
    if dep_items:
        payload["selected"] = dep_items[0]
    elif last_dep:
        payload["lastDeparture"] = last_dep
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
    raw_dest = (args.get("destination") or "").strip() or None
    destination = None if _is_show_all(raw_dest) else raw_dest

    # "A에서 B" 원문 파싱 보강
    m_ft = re.search(r"([가-힣a-zA-Z0-9()]+)\s*(?:에서|발)\s*([가-힣a-zA-Z0-9()]+)", user_message)
    inferred_campus: str | None = None
    if m_ft:
        po, pd = m_ft.group(1).strip(), m_ft.group(2).strip()
        if pd and "시내" not in pd and "버스" not in pd:
            on, dn = normalize_place(po), normalize_place(pd)
            if _is_campus_word(dn) and not _is_campus_word(on):
                origin_filter, destination = po, pd
            elif _is_campus_word(on) and not _is_campus_word(dn):
                origin_filter, destination = None, pd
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

    after_str = constraints.after_time or (str(args.get("afterTime")).strip() if args.get("afterTime") else None)
    before_str = (str(args.get("beforeTime")).strip() if args.get("beforeTime") else None) or constraints.before_time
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

        for rkey in route_keys:
            rname = rkey.replace("_UP", "").replace("_DOWN", "")
            stops = _load_route_stops(db, rkey)
            ref_idx = _find_stop_index(stops, reference_stop_query) if stops else None
            if stops and ref_idx is None:
                continue  # 질문한 정류장을 거치지 않는 노선 제외 (종점 폴백 금지!)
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

        card = {
            "type": "city_bus",
            "campus": target_campus,
            "departureOrigin": origin_filter or (f"{target_campus}캠퍼스"),
            "destinationFilter": destination or (f"{target_campus}캠퍼스" if heading_to_campus else None),
            "isHeadingToCampus": heading_to_campus,
            "locationMode": True,
            "referenceStopName": ref_display,
            "departures": [],
            "livePositions": top_live,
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
        if top_live:
            payload["selected"] = top_live[0]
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
        for t in entry.get("시간표", []):
            dt = _parse_hhmm_to_dt(now.date(), str(t), now.tzinfo)
            if dt is None:
                continue
            item: dict[str, Any] = {
                "routeName": rname,
                "destination": terminus,
                "departureTime": format_hm(dt),
                "origin": origin_stop,
                "isTerminusDeparture": True,
            }
            ml = _minutes_left(dt, now)
            if ml is not None:
                item["minutesLeft"] = ml
            all_deps.append((dt, item))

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
            "afterTime": after_str,
            "lastDeparture": last_dep,
            "intent": intent,
            "matchingCount": len(filtered_bus),
        }
        if top_deps
        else None
    )
    payload = {
        "mode": "timetable",
        "campus": target_campus,
        "intent": intent,
        "matchingCount": len(filtered_bus),
        "upcoming": top_deps[:4],
    }
    if top_deps:
        payload["selected"] = top_deps[0]
    elif last_dep:
        payload["lastDeparture"] = last_dep
    detail = (
        f"{target_campus}캠퍼스 · {top_deps[0]['routeName']}번 {top_deps[0]['departureTime']} 등 {len(filtered_bus)}편"
        if top_deps
        else f"{target_campus}캠퍼스 · 조건에 맞는 버스 없음"
    )
    return ToolExecutionResult(payload=payload, card=card, detail=detail)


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

    raw_day = (args.get("dayType") or "").strip()
    day_type = raw_day if raw_day in ("평일", "주말") else ("주말" if now.weekday() >= 5 else "평일")
    raw_dir = (args.get("direction") or "").strip()
    want_up = any(k in raw_dir for k in ("상행", "서울", "청량리", "광운대", "수원"))
    want_down = any(k in raw_dir for k in ("하행", "신창", "온양"))

    after_dt = (
        parse_korean_clock(now, str(args.get("afterTime")), now=now, infer_campus_am_pm=True)
        if args.get("afterTime")
        else None
    )
    before_dt = (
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
        if after_dt is not None:
            if dt < after_dt:
                continue
        elif dt <= now:
            continue
        if before_dt is not None and dt > before_dt:
            continue
        item: dict[str, Any] = {
            "departureTime": format_hm(dt),
            "destination": row.arrival_station or "",
            "isExpress": bool(row.is_express),
        }
        ml = _minutes_left(dt, now)
        if ml is not None:
            item["minutesLeft"] = ml
        by_dir.setdefault(direction, []).append((dt, item))

    trains_by_dir: dict[str, list[dict[str, Any]]] = {}
    for direction, items in by_dir.items():
        items.sort(key=lambda x: x[0])
        trains_by_dir[direction] = [x[1] for x in items[:3]]

    # 실시간 도착 정보도 Redis에 있으면 가볍게 참고 필드로 붙인다.
    realtime = subway_router.get_latest_subway_data(station) or []
    rt_summary = [
        {
            "direction": r.get("updnLine"),
            "trainLine": r.get("trainLineNm"),
            "message": r.get("arvlMsg2"),
        }
        for r in realtime[:2]
        if isinstance(r, dict)
    ]

    card = {
        "type": "subway",
        "stationName": station,
        "dayType": day_type,
        "trainsByDirection": trains_by_dir,
    }
    payload: dict[str, Any] = {
        "station": station,
        "dayType": day_type,
        "upcomingByDirection": trains_by_dir,
    }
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
def run_get_weather(
    *,
    db: Session,
    args: dict[str, Any],
    default_campus: str,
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

    forecast = build_forecast_view(get_weather_state(), campus_code, now)
    if not forecast.available or forecast.current is None:
        return ToolExecutionResult(
            payload={"campus": campus, "available": False},
            detail="날씨 정보 없음",
        )

    cur = forecast.current
    today = forecast.daily[0] if forecast.daily else None
    next_hour = forecast.hourly[0] if forecast.hourly else None

    card = {
        "type": "weather",
        "campus": campus,
        "temperature": cur.temperature,
        "condition": cur.condition,
        "isDay": cur.is_day,
        "minTemp": today.min_temperature if today else None,
        "maxTemp": today.max_temperature if today else None,
        "humidity": cur.humidity,
        "windSpeed": cur.wind_speed,
        "rainProbability": next_hour.precipitation_probability if next_hour else None,
    }
    payload = {
        "campus": campus,
        "available": True,
        "current": {
            "tempC": cur.temperature,
            "cond": cur.condition,
            "humidity": cur.humidity,
            "windMs": cur.wind_speed,
        },
        "hourlyNext4": [
            {
                "time": format_hm(h.time.astimezone(KST)),
                "temp": h.temperature,
                "cond": h.condition,
                "rainProb": h.precipitation_probability,
            }
            for h in forecast.hourly[:4]
        ],
        "dailyNext3": [
            {
                "date": d.date.strftime("%m-%d"),
                "min": d.min_temperature,
                "max": d.max_temperature,
                "am": d.am_condition,
                "pm": d.pm_condition,
                "amRain": d.am_precipitation_probability,
                "pmRain": d.pm_precipitation_probability,
            }
            for d in forecast.daily[:3]
        ],
    }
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
    if not keyword:
        active_em = (
            db.query(EmergencyNotice)
            .filter(EmergencyNotice.end_at >= now)
            .order_by(EmergencyNotice.created_at.desc())
            .limit(2)
            .all()
        )
        for em in active_em:
            emergencies.append(
                {
                    "title": em.title,
                    "category": str(em.category.value if hasattr(em.category, "value") else em.category),
                    "preview": (em.content or "")[:60],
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
        }
        if card_notices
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
# 시각·정류장 교차 검증기 (환각 방어)
# ---------------------------------------------------------------------------
_CLOCK_PATTERN = re.compile(
    r"(?:(오전|오후|아침|저녁|밤|새벽|낮)\s*)?"
    r"(?:(\d{1,2})\s*:\s*(\d{2})"
    r"|(\d{1,2})\s*시(?!간)(?:\s*(반|(\d{1,2})\s*분))?"
    r"|(열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?!간)(?:\s*(반|(\d{1,2})\s*분))?)"
)


def _extract_clock_candidates(text: str) -> list[tuple[str, set[str]]]:
    out: list[tuple[str, set[str]]] = []
    for m in _CLOCK_PATTERN.finditer(text):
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
    if ctype == "shuttle_journey":
        journeys = card.get("journeys") or []
        origin, dest = card.get("origin", ""), card.get("destination", "")
        if not journeys:
            last = card.get("lastDeparture")
            return (
                f"{origin}에서 {dest} 가는 조건에 맞는 셔틀이 없어요. (막차 {last})"
                if last
                else f"{origin}에서 {dest} 방면 셔틀 운행이 없어요."
            )
        first = journeys[0]
        return f"{origin}에서 {dest} 가는 셔틀은 {first['departureTime']} 출발({first['arrivalTime']} 도착)이에요."

    if ctype == "shuttle_departures":
        deps = card.get("departures") or []
        campus = card.get("campus", "")
        if not deps:
            return f"{campus}캠퍼스 조건에 맞는 셔틀이 없어요."
        first = deps[0]
        return f"{campus}캠퍼스 다음 셔틀은 {first['departureTime']}({first['routeName']})이에요."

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
            return "조건에 맞는 시내버스가 없어요."
        first = deps[0]
        return f"다음 시내버스는 {first['routeName']}번 {first['departureTime']} 출발이에요."

    return ""


def verify_answer_against_cards(model_text: str, cards: list[dict[str, Any]]) -> tuple[str, bool, str | None]:
    """단일 교통 카드(셔틀/시내버스)와 모델 답변의 시각·실시간 정류장 불일치를 검증·교정한다."""
    if len(cards) != 1:
        return model_text, False, None
    card = cards[0]
    ctype = card.get("type")
    clocks = _extract_clock_candidates(model_text)

    if ctype == "shuttle_journey":
        journeys = card.get("journeys") or []
        allowed = {
            t
            for j in journeys
            for t in (j.get("departureTime"), j.get("arrivalTime"))
            if t
        }
        for key in ("afterTime", "arriveBy"):
            if card.get(key):
                allowed.add(card[key])
        if not journeys and card.get("lastDeparture"):
            allowed.add(card["lastDeparture"])
        for raw, cands in clocks:
            if not (cands & allowed):
                return _format_grounded_card_answer(card), True, f"조회 결과에 없는 시각({raw})"
        if journeys:
            primary = journeys[0]["departureTime"]
            if not any(primary in cands for _, cands in clocks):
                return _format_grounded_card_answer(card), True, f"핵심 출발 시각({primary}) 누락"
        return model_text, False, None

    if ctype == "city_bus" and card.get("locationMode"):
        live = card.get("livePositions") or []
        if live:
            first = live[0]
            if first["routeName"] not in model_text or first["currentStation"] not in model_text:
                return (
                    _format_grounded_card_answer(card),
                    True,
                    f"핵심 실시간 버스({first['routeName']} · {first['currentStation']}) 누락",
                )
        return model_text, False, None

    return model_text, False, None
