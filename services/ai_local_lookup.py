"""서버가 답하지 않고 앱이 직접 조회해야 하는 질문을 앱에 넘기는 신호를 만든다.

- 시내버스: 서버는 사용자 위치를 받지도 추정하지도 않는다. 모델이 현재 위치가 필요하다고 고르면
  질문에서 읽어 낸 조건(노선·목적지)만 돌려주고, 정류장 찾기와 조회는 앱이 기기 안에서 한다.
- 택시팟: AI 서버는 로그인한 사용자를 모른다. 질문에서 읽어 낸 조건(출발지·도착지·시각)만 돌려주고,
  앱이 로그인된 계정으로 택시팟 API를 조회한다. 그래서 차단·이용 제한이 그대로 적용된다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from services.ai_gemini import TAXI_PARTY_TOOL, GeminiFunctionCall
from services.ai_light import needs_more_tools
from services.ai_time_parser import (
    format_hm,
    is_here_word,
    parse_korean_clock,
    parse_shuttle_constraints,
)


CITY_BUS_TOOL = "get_city_bus"

_ROUTE_PATTERN = re.compile(r"순환\s*5|\b(?:1000|810|820|821|822|24|81)(?=\s*번|\b)")

# "가장 빨리 오는 게 뭐야?"처럼 노선을 고르지 않은 질문. 앞 답변에 나온 노선으로 좁히면 안 된다.
_ANY_ROUTE_PATTERN = re.compile(r"뭐|뭔|뭘|무슨\s*버스|어떤\s*버스|몇\s*번|가장|제일|아무")

# 모델이 출발지 인자를 빠뜨려도 원문에 출발 장소가 있으면 현재 위치를 쓰지 않는다.
_NAMED_ORIGIN_PATTERN = re.compile(
    r"(?:학교|캠퍼스|[아천]캠|호서대|기숙사|역|터미널|마을|병원|각원사|온양|배방|탕정|두정|정문|후문)\s*(?:에서|출발)"
)


def _place_arg(args: dict[str, Any], name: str) -> str | None:
    """장소 인자를 읽는다. 비었거나 "여기" 같은 표현이면 None."""
    value = str(args.get(name) or "").strip()[:40]
    return None if not value or is_here_word(value) else value


def _wants_current_location(args: dict[str, Any]) -> bool:
    return args.get("useCurrentLocation") is True or is_here_word(str(args.get("origin") or ""))


def _single_route(message: str, calls: Sequence[dict[str, Any]]) -> str | None:
    """사용자가 노선 하나를 물었으면 그 번호를, 여러 노선이나 아무 노선이나 물었으면 None을 반환한다."""
    texts = [message]
    if not _ROUTE_PATTERN.search(message):
        if _ANY_ROUTE_PATTERN.search(message):
            return None
        texts = [str(args.get("route") or "") for args in calls]
    routes = {re.sub(r"\s+", "", route) for text in texts for route in _ROUTE_PATTERN.findall(text)}
    return routes.pop() if len(routes) == 1 else None


def build_city_bus_local_lookup(
    *,
    message: str,
    function_calls: Sequence[GeminiFunctionCall],
    now: datetime,
) -> dict[str, Any] | None:
    """앱이 현재 위치로 직접 답할 질문이면 조회 조건을, 서버가 답할 질문이면 None을 반환한다."""
    # 노선을 비교하는 질문은 모델이 노선마다 따로 호출하므로 시내버스 호출끼리는 하나로 합친다.
    if not function_calls or any(call.name != CITY_BUS_TOOL for call in function_calls):
        return None
    calls = [call.args for call in function_calls]
    if any(not _wants_current_location(args) or _place_arg(args, "origin") for args in calls):
        return None
    if len({_place_arg(args, "destination") for args in calls}) > 1:
        return None
    args = calls[0]
    if _NAMED_ORIGIN_PATTERN.search(message):
        return None
    # 중간 정류장은 시간표가 없어 첫차·막차·다른 날·특정 시각은 기점 시간표로만 답할 수 있다.
    constraints = parse_shuttle_constraints(message, now)
    if (
        constraints.intent in ("first", "last")
        or constraints.after_time
        or constraints.before_time
        or constraints.arrive_by
        or (constraints.resolved_date and constraints.resolved_date.target_date != now.date())
    ):
        return None
    if any(needs_more_tools(args) for args in calls):
        return None

    destination = _place_arg(args, "destination")
    # 캠퍼스를 밝히지 않은 "학교"를 모델이 설정 캠퍼스로 바꾸면 다른 지역에서 못 찾으므로 말한 그대로 넘긴다.
    if (
        destination
        and "캠퍼스" in destination
        and re.search(r"학교|호서대", message)
        and not re.search(r"아산|천안|[아천]캠", message)
    ):
        destination = "학교"
    campus = args.get("campus")
    lookup_args = {
        "campus": campus if campus in ("아산", "천안") else None,
        "destination": destination,
        "route": _single_route(message, calls),
    }
    return {"tool": CITY_BUS_TOOL, "args": {k: v for k, v in lookup_args.items() if v}}


_HM_PATTERN = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_MIDNIGHT_PATTERN = re.compile(r"(?:밤|새벽)\s*(?:12|열두)\s*시|자정")
_DAY_PERIOD_PATTERN = re.compile(r"오전|오후|아침|낮|저녁|밤|새벽")


def _time_arg(args: dict[str, Any], name: str) -> str | None:
    match = _HM_PATTERN.fullmatch(str(args.get(name) or "").strip())
    return f"{int(match.group(1)):02d}:{match.group(2)}" if match else None


def _date_arg(args: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(str(args.get("date") or "").strip())
    except ValueError:
        return None


def _message_clock(message: str, day: date, now: datetime) -> str | None:
    """질문에 적힌 시각. 오전·오후를 밝히지 않았으면 셔틀과 같은 규칙으로 고른다."""
    if _MIDNIGHT_PATTERN.search(message):
        return "00:00"
    base = datetime(day.year, day.month, day.day, tzinfo=now.tzinfo)
    # 지금 시각에 견준 추론은 오늘 출발에만 맞다.
    clock = parse_korean_clock(
        base, message, now=now if day == now.date() else None, infer_campus_am_pm=True
    )
    if clock is None:
        return None
    # 밤에 "12시"라고 하면 지난 정오가 아니라 다가올 자정이다.
    if (
        clock.hour == 12
        and day == now.date()
        and now.hour >= 13
        and not _DAY_PERIOD_PATTERN.search(message)
    ):
        return f"00:{clock.minute:02d}"
    return format_hm(clock)


def build_taxi_lookup(
    *,
    message: str,
    function_calls: Sequence[GeminiFunctionCall],
    now: datetime,
) -> dict[str, Any] | None:
    """택시팟 도구를 부른 질문이면 앱이 조회할 조건을, 아니면 None을 반환한다."""
    args = next((call.args for call in function_calls if call.name == TAXI_PARTY_TOOL), None)
    if args is None:
        return None

    constraints = parse_shuttle_constraints(message, now)
    said_day = constraints.resolved_date.target_date if constraints.resolved_date else None
    day = said_day or _date_arg(args) or now.date()
    clock = _message_clock(message, day, now)
    if clock is None:
        # 시각을 말하지 않으면 모델이 현재 시각을 채우기도 한다. 조건으로 쓰면 지난 시각으로 안내된다.
        args = {k: v for k, v in args.items() if v != format_hm(now)}
    after, before = _time_arg(args, "afterTime"), _time_arg(args, "beforeTime")
    around: str | None = None
    if constraints.offset_minutes is not None and constraints.after_time:
        # "30분 뒤에 출발"은 그 시각 이후 전부가 아니라 그 무렵을 뜻한다.
        around, after, before = constraints.after_time, None, None
    elif constraints.after_time or constraints.before_time or constraints.arrive_by:
        after = constraints.after_time
        before = constraints.before_time or constraints.arrive_by
    elif clock is not None and not (after and before):
        around, after, before = clock, None, None
    elif not after and not before:
        around = _time_arg(args, "time")

    # 날짜 없이 이른 새벽 시각을 말했는데 이미 지났으면 다음 날 새벽이다.
    first = around or after or before
    if said_day is None and day == now.date() and first and first < "06:00" and first < format_hm(now):
        day += timedelta(days=1)

    lookup_args = {
        "departure": _place_arg(args, "departure"),
        "destination": _place_arg(args, "destination"),
        "date": day.isoformat(),
        "time": around,
        "afterTime": after,
        "beforeTime": before,
    }
    return {"tool": TAXI_PARTY_TOOL, "args": {k: v for k, v in lookup_args.items() if v}}
