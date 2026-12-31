"""단순 질문용 '가벼운 2차 호출' 판단과 프롬프트 조립.

도구 1개로 답이 정해진 질문은 도구 스키마·전체 프롬프트·장황한 JSON을 다시 보내지 않고
질문 + 짧은 사실 요약만으로 답변 문장을 만든다. 이어지는 질문이면 최근 대화 몇 줄을 덧붙인다. 더 찾아봐야 하는지는 모델이
도구를 부를 때 표시하고, 그러면 None을 반환해 추가 도구를 부를 수 있는 전체 호출로 넘긴다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from schemas.ai import AiHistoryMessage
from services.ai_gemini import NEEDS_MORE_ARG
from services.ai_time_parser import format_hm, weekday_korean
from services.ai_tools import ToolExecutionResult
from services.weather_kma import KST


LIGHT_SYSTEM_INSTRUCTION = (
    "You are Hotong, the Hoseo University campus transport and life assistant.\n"
    "- Reply in natural, friendly Korean 해요체.\n"
    "- Skip greetings, self-introductions, and meta-openers (e.g. '안녕하세요', '호통이에요', '안내해 드릴게요') unless the user greeted you.\n"
    "- Use only the given facts. If they do not state what was asked (e.g. cash, outsiders, wheelchair, a phone number), "
    "say '확인된 안내가 없어요'; never infer restrictions or add contacts, places, or procedures they do not state.\n"
    "- '이전 대화' only shows what the question refers to; take every time and fact from '정보' and '날짜 정보', not from it.\n"
    "- '지금' is only for your reference; do not mention the current date or time unless asked.\n"
    "- For transport, the app shows the timetable card with your answer, so never read out its list. "
    "Say only the one departure that answers the question (with arrival time when given; one per direction if both are given) "
    "and anything the card cannot show, such as a reason or a caution. For notices, mention every title.\n"
    "- Stay warm and natural."
)

_HISTORY_MESSAGES = 4
_HISTORY_TEXT_LIMIT = 100

_TOPIC_PATTERNS: dict[str, re.Pattern[str]] = {
    "get_shuttle": re.compile(r"셔틀"),
    "get_city_bus": re.compile(r"버스|\d+\s*번|순환\s*5"),
    "get_subway": re.compile(r"지하철|1호선|전철"),
    # 'KTX역'은 장소 이름이라 열차를 물은 것으로 보지 않는다.
    "get_train": re.compile(r"기차(?!\s*역)|열차|ktx(?!\s*역)|케텍스(?!\s*역)|케이티엑스|srt|itx|무궁화|새마을|누리로|코레일", re.IGNORECASE),
    "get_weather": re.compile(
        r"날씨|기온|온도|우산|미세먼지|더워|추워|(?:비|눈)(?:가|이|도|는)?\s*(?:와|오|올|내|예보|소식)"
    ),
    "get_notices": re.compile(r"공지"),
    "get_campus_guide": re.compile(
        r"요금|얼마|가격|무료|유료|결제|교통카드|탑승\s*조건|학사\s*일정|개강|종강|"
        r"정류장|타는\s*곳|승차|분실물|문의처|연락처|통학버스|사용법|이용\s*방법"
    ),
}


def needs_more_tools(args: dict[str, Any]) -> bool:
    """이 조회 하나로 답이 끝나는지는 모델이 도구를 부르며 직접 표시한다. 표시가 없으면 더 찾을 수 있게 둔다."""
    return args.get(NEEDS_MORE_ARG) is not False


def _history_lines(history: Sequence[AiHistoryMessage]) -> str:
    lines = []
    for h in history[-_HISTORY_MESSAGES:]:
        text = " ".join(h.text.split())
        if len(text) > _HISTORY_TEXT_LIMIT:
            text = text[:_HISTORY_TEXT_LIMIT] + "…"
        lines.append(f"{'사용자' if h.role == 'user' else '호통'}: {text}")
    return "이전 대화:\n" + "\n".join(lines) + "\n" if lines else ""


def can_answer_with_defaults(message: str) -> bool:
    """수단이나 주제 하나를 직접 말한 질문은 기본 캠퍼스·역으로 답할 수 있어 되물을 필요가 없다."""
    text = re.sub(r"셔틀\s*버스", "셔틀", message)
    # "그거 얼마야?"는 요금이라는 것만 알 뿐 무엇의 요금인지 모르므로 안내 표현은 세지 않는다.
    named = any(
        pattern.search(text) for name, pattern in _TOPIC_PATTERNS.items() if name != "get_campus_guide"
    )
    return named


def should_stop_for_clarification(
    *,
    message: str,
    tool_name: str,
    args: dict[str, Any],
    result: ToolExecutionResult,
) -> bool:
    """카드 없이 역질문만 나왔고 사용자가 수단을 직접 정했다면 모델을 다시 부르지 않는다.

    "천안역 어떻게 가?"처럼 수단이 열린 질문은 다른 도구를 찾아볼 수 있게 계속 진행한다.
    """
    if tool_name == "ask_user":
        return result.clarification is not None
    topic = _TOPIC_PATTERNS.get(tool_name)
    return bool(
        result.clarification is not None
        and result.card is None
        and topic is not None
        and topic.search(message)
        # 목적지를 되물었으면 답을 들어야 다음 조회도 할 수 있다.
        and (result.payload.get("asked") or not needs_more_tools(args))
    )


def build_light_prompt(
    *,
    message: str,
    tool_name: str,
    args: dict[str, Any],
    result: ToolExecutionResult,
    now: datetime,
    history: Sequence[AiHistoryMessage] = (),
    day_notes: str = "",
) -> str | None:
    """가벼운 호출로 답할 수 있으면 사용자 프롬프트를, 아니면 None을 반환한다."""
    if result.clarification is not None or result.payload.get("error"):
        return None
    if tool_name != "get_campus_guide" and result.card is None and not result.facts:
        return None
    if needs_more_tools(args):
        return None
    # 이어지는 질문에 맞는 안내가 없으면 앞 대화까지 보고 다시 판단하게 한다.
    if history and tool_name == "get_campus_guide" and not result.payload.get("matched"):
        return None

    facts = result.facts or (
        _guide_facts(result.card, result.payload)
        if tool_name == "get_campus_guide"
        else _summarize(result.card, result.payload)
        if result.card is not None
        else ""
    )
    if not facts and result.card is not None:
        facts = _empty_facts(result.card, result.payload)
    if not facts:
        return None
    dt = now.astimezone(KST)
    day_line = f"\n날짜 정보: {day_notes}" if day_notes else ""
    return (
        f"{_history_lines(history)}"
        f"질문: {message}\n"
        f"지금: {dt.strftime('%Y-%m-%d')}({weekday_korean(dt.weekday())}) {format_hm(dt)}\n"
        f"정보: {facts}{day_line}"
    )


# ---------------------------------------------------------------------------
# 도구별 사실 요약 (결과가 0건이면 빈 문자열)
# ---------------------------------------------------------------------------
def _summarize(card: dict[str, Any], payload: dict[str, Any]) -> str:
    ctype = card.get("type")
    if ctype == "shuttle_journey":
        return _shuttle_journey_facts(card)
    if ctype == "shuttle_departures":
        return _shuttle_departures_facts(card)
    if ctype == "city_bus":
        return _city_bus_facts(card)
    if ctype == "subway":
        return _subway_facts(card, payload)
    if ctype == "weather":
        return _weather_facts(payload)
    if ctype == "notices":
        return _notices_facts(payload)
    return ""


def _empty_facts(card: dict[str, Any], payload: dict[str, Any]) -> str:
    """셔틀·시내버스 조회가 0건일 때의 사실. 막차가 있으면 '운행 없음'과 구분해 준다."""
    ctype = card.get("type")
    if ctype == "city_bus" and card.get("locationMode"):
        coming = "; ".join(
            f"{d['routeName']}번 {d['departureTime']} {d['origin']} 출발{_left(d)}"
            for d in card.get("departures") or []
        )
        fact = f"시내버스 실시간 위치: {card.get('referenceStopName')} 정류장으로 접근 중인 버스 없음"
        return f"{fact}. 다음 기점 출발(중간 정류장 도착 시각 아님): {coming}" if coming else fact

    # '셔틀버스 미운행(방학)' 같은 시간표 이름보다 공휴일·주말이 실제 이유에 가깝다.
    day = f"{card.get('dateLabel')} {payload.get('dayKind') or card.get('scheduleType')}"
    if ctype == "shuttle_journey":
        head = f"셔틀 {card['origin']}→{card['destination']}, {day}"
    elif ctype == "shuttle_departures":
        head = f"셔틀 {card['campus']}캠퍼스 출발, {day}"
    elif ctype == "city_bus":
        head = f"시내버스 시간표, {'캠퍼스행' if card.get('isHeadingToCampus') else '캠퍼스 출발'}, 오늘"
    else:
        return ""
    last = card.get("lastDeparture")
    if not last:
        return f"{head}: 이날 운행 없음"
    return f"{head}, {_condition_label(card)}: 조건에 맞는 편 없음. 이날 막차는 {last} 출발"


def _left(item: dict[str, Any]) -> str:
    return f", {item['minutesLeft']}분 남음" if item.get("minutesLeft") is not None else ""


def _condition_label(card: dict[str, Any]) -> str:
    intent = card.get("intent")
    if intent == "first":
        return "첫차"
    if intent == "last":
        return "막차"
    if card.get("arriveBy"):
        return f"{card['arriveBy']}까지 도착하는 편(늦게 출발하는 순)"
    if card.get("afterTime"):
        return f"{card['afterTime']} 이후 편"
    return "다음 편"


def _count_label(card: dict[str, Any], shown: int) -> str:
    total = int(card.get("matchingCount") or 0)
    return f" (조건에 맞는 {total}편 중 {shown}편)" if total > shown else ""


def _shuttle_journey_facts(card: dict[str, Any]) -> str:
    journeys = card.get("journeys") or []
    if not journeys:
        return ""
    items = "; ".join(
        f"{j['departureTime']} 출발→{j['arrivalTime']} 도착{_left(j)}" for j in journeys
    )
    return (
        f"셔틀 {card['origin']}→{card['destination']}, {card['dateLabel']} {card['scheduleType']}, "
        f"{_condition_label(card)}{_count_label(card, len(journeys))}: {items}"
    )


def _shuttle_departures_facts(card: dict[str, Any]) -> str:
    departures = card.get("departures") or []
    if not departures:
        return ""
    items = "; ".join(f"{d['departureTime']} {d['routeName']}{_left(d)}" for d in departures)
    return (
        f"셔틀 {card['campus']}캠퍼스 출발, {card['dateLabel']} {card['scheduleType']}, "
        f"{_condition_label(card)}{_count_label(card, len(departures))}: {items}"
    )


def _city_bus_facts(card: dict[str, Any]) -> str:
    direction = "캠퍼스행" if card.get("isHeadingToCampus") else "캠퍼스 출발"
    if card.get("locationMode"):
        live = card.get("livePositions") or []
        if not live:
            return ""
        items = "; ".join(
            f"{b['routeName']}번 현재 {b['currentStation']}({b['statusLabel']})" for b in live
        )
        return f"시내버스 실시간 위치, {direction}, 기준 정류장 {card.get('referenceStopName')}: {items}"

    departures = card.get("departures") or []
    if not departures:
        return ""
    items = "; ".join(
        f"{d['routeName']}번 {d['departureTime']} {d['origin']} 출발→{d['destination']}{_left(d)}"
        for d in departures
    )
    return (
        f"시내버스 시간표, {direction}, {_condition_label(card)}"
        f"{_count_label(card, len(departures))}, 시각은 기점 출발 기준(중간 정류장 도착 시각 아님): {items}"
    )


def _subway_facts(card: dict[str, Any], payload: dict[str, Any]) -> str:
    groups = [
        f"{direction} "
        + ", ".join(
            f"{t['departureTime']} {t['destination']}행{' 급행' if t.get('isExpress') else ''}"
            + (f"({t['minutesLeft']}분 남음)" if t.get("minutesLeft") is not None else "")
            for t in trains
        )
        for direction, trains in (card.get("trainsByDirection") or {}).items()
        if trains
    ]
    if not groups:
        return ""
    label = {"first": "첫차", "last": "막차"}.get(card.get("intent"), "방향별 최대 3편")
    if len(groups) > 1 and card.get("intent"):
        label += "(두 방향 모두 안내)"
    # 공휴일에는 평일이어도 주말 시간표를 쓰므로 날짜와 시간표 종류를 함께 알려 준다.
    day = f"{payload['date']}에 적용되는 " if payload.get("date") else ""
    parts = [f"1호선 {card['stationName']}역 {day}{card['dayType']} 시간표 {label}: " + "; ".join(groups)]
    realtime = [
        f"{r.get('direction')} {r.get('trainLine')} {r.get('message')}"
        for r in payload.get("realtimeArrivals") or []
    ]
    if realtime:
        parts.append("실시간: " + "; ".join(realtime))
    if payload.get("note"):
        parts.append(str(payload["note"]))
    return ". ".join(parts)


def _val(value: Any, unit: str = "") -> str:
    return "정보없음" if value is None else f"{value}{unit}"


def _weather_facts(payload: dict[str, Any]) -> str:
    cur = payload.get("current")
    if not cur:
        return ""
    parts = [
        f"{payload['campus']}캠퍼스 현재 {_val(cur['tempC'], '°C')} {cur['cond']}, "
        f"습도 {_val(cur['humidity'], '%')}, 바람 {_val(cur['windMs'], 'm/s')}"
    ]
    target_hour = payload.get("targetHour")
    if isinstance(target_hour, dict):
        parts.append(
            f"요청 시각({target_hour['time']}): {_val(target_hour['temp'], '°')} "
            f"{target_hour['cond']} 강수 {_val(target_hour['rainProb'], '%')}"
        )
    hourly_src = payload.get("hourly") or payload.get("hourlyNext4") or []
    hourly = [
        f"{h['time']} {_val(h['temp'], '°')} {h['cond']} 강수 {_val(h['rainProb'], '%')}"
        for h in hourly_src
    ]
    if hourly:
        parts.append("시간별: " + "; ".join(hourly))
    daily_src = payload.get("daily") or payload.get("dailyNext3") or []
    daily = [
        f"{d['date']} {_val(d['min'], '°')}~{_val(d['max'], '°')} "
        f"오전 {d['am']} {_val(d['amRain'], '%')}, 오후 {d['pm']} {_val(d['pmRain'], '%')}"
        for d in daily_src
    ]
    if daily:
        parts.append("일별(강수확률): " + "; ".join(daily))
    return "\n".join(parts)


def _notices_facts(payload: dict[str, Any]) -> str:
    notices = payload.get("notices") or []
    if not notices:
        return ""
    lines = [f"긴급공지: {e['title']} - {e['preview']}" for e in payload.get("emergencyNotices") or []]
    lines.extend(f"공지({n['date']}): {n['title']} - {n['preview']}" for n in notices)
    return "\n".join(lines)


def _guide_facts(card: dict[str, Any] | None, payload: dict[str, Any]) -> str:
    mode = payload.get("mode")
    if mode == "shuttle_stations":
        if not payload.get("matched"):
            names = ", ".join(payload.get("availableStations") or [])
            return f"요청한 정류장({payload.get('requestedStation')})을 찾지 못함. 등록된 정류장: {names}"
        if payload.get("scope") == "all":
            names = ", ".join(payload.get("stationNames") or [])
            return f"활성 셔틀 정류장 총 {payload.get('count')}곳: {names}. 상세 탑승 위치·사진·지도는 카드에서 확인 가능."
        stations = payload.get("stations") or []
        if not stations and card is not None:
            stations = card.get("stations") or []
        return "\n".join(
            f"정류장 {s.get('name')}: {s.get('description') or '상세 위치는 카드 지도 참고'}"
            for s in stations
        )
    if mode == "faq":
        if not payload.get("matched"):
            return "등록된 안내 없음. 추측하지 말고 확인된 안내가 없다고만 답할 것."
        guides = payload.get("guides") or []
        note = (
            "아래 안내 중 질문에 맞는 것만 쓰고 나머지는 언급하지 말 것. 맞는 것이 없으면 확인된 안내가 없다고만 답할 것.\n"
            if len(guides) > 1
            else ""
        )
        if payload.get("note"):
            note += f"{payload['note']}\n"
        return note + "\n".join(
            f"[{g.get('category')}] {g.get('title')}: {g.get('content')}"
            for g in guides
        )
    return ""
