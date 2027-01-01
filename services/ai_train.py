"""호통 AI의 KTX·일반열차 시간표 조회."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from itertools import product
from typing import Any

from services import train_timetable
from services.ai_time_parser import (
    format_date_label,
    format_hm,
    is_here_word,
    normalize_place,
    parse_shuttle_constraints,
    resolve_korean_date,
    weekday_korean,
)
from services.ai_tools import (
    ToolExecutionResult,
    extract_clock_candidates,
    _format_grounded_card_answer,
    _is_campus_word,
    _minutes_left,
    _parse_hhmm_to_dt,
    clocks_in_results,
)
from services.train_timetable import Train, TrainDataError


logger = logging.getLogger(__name__)

TRAIN_TOOL = "get_train"

_SHOWN_PER_STATION = 3
_DAY_START_HOUR = 4  # 자정을 넘긴 열차는 전날 운행의 막차로 본다.
_PUBLISHED_DAYS = 30

# 이용자가 이름으로 고른 열차 종류. 이름은 시간표의 열차 종류에 들어 있는 말이다.
NAMED_TRAIN_KINDS = {
    "KTX": r"ktx(?!\s*역)|케텍스(?!\s*역)|케이티엑스",
    "SRT": r"srt",
    "ITX-마음": r"itx\W*마음",
    "새마을": r"새마을",
    "무궁화": r"무궁화",
    "누리로": r"누리로",
}

_TRANSFER_MINUTES = 5  # 셔틀에서 내려 열차를 타기까지 두는 여유.

_SHUTTLE_MAY_BE_LATE = "셔틀은 도로 사정에 따라 늦을 수 있으니 여유 있는 열차를 고르는 게 좋아요."
_CHECK_KORAIL = "지연 여부와 남은 좌석은 코레일 앱에서 확인해 주세요."
_ANSWER_RULE = (
    "앱이 열차 카드를 함께 보여 주므로 출발역마다 맨 앞 열차 하나만 출발 시각, 도착역과 도착 시각, 종류로 말할 것. "
    "요금·열차 번호·좌석·지연은 물었을 때만 코레일 앱에서 확인하라고 할 것."
)

# 도시 이름만 말하면 그 도시의 역을 함께 찾는다. '서울역'처럼 역까지 말하면 그 역만 본다.
_CITY_STATIONS = {
    "서울": ["서울", "용산"],
    "광주": ["광주송정", "광주"],
    "대구": ["동대구", "대구", "서대구"],
    "창원": ["창원중앙", "창원"],
    "김천": ["김천구미", "김천"],
    "울산": ["울산", "태화강"],
}
_STATION_ALIASES = {"여수": "여수expo", "여수엑스포": "여수expo", "srt수서": "수서"}


def _is_local(raw: str | None) -> bool:
    """학교 쪽 역이거나, 말하지 않아 학교 쪽으로 봐도 되는 장소인지."""
    norm = normalize_place(raw or "")
    return not norm or is_here_word(raw) or _is_campus_word(norm) or _local_name(norm) is not None


def _local_name(norm: str) -> str | None:
    name = re.sub(r"역$", "", norm)
    if name in ("천안아산", "ktx"):
        return "천안아산"
    if name in ("천안", "아산"):
        return name
    return "온양온천" if name in ("온양", "온양온천") else None


def _was_said(raw: str | None, conversation: str) -> bool:
    """모델은 출발역을 말하지 않아도 천안아산역을 자주 채운다. 대화에 나온 역만 이용자가 고른 역으로 본다."""
    name, said = _local_name(normalize_place(raw or "")), normalize_place(conversation)
    return name is not None and (name[:2] if name == "온양온천" else name) in said.replace("ktx역", "천안아산")


def said_train_type(raw: str | None, conversation: str) -> str:
    """'기차'라고만 물어도 모델이 KTX로 채울 때가 있어, 대화에 나온 종류만 이용자가 고른 것으로 본다."""
    pattern = {"KTX": r"ktx(?!역)|srt|케텍스(?!역)|케이티엑스|고속", "일반열차": r"일반|무궁화|새마을|마음|itx|누리로"}.get(raw or "")
    return raw if pattern and re.search(pattern, normalize_place(conversation)) else "전체"


def _local_stations(raw: str | None, train_type: str) -> list[str]:
    """KTX는 천안아산역에만 서고, 걸어서 이어진 아산역에는 일반열차만 선다."""
    norm = normalize_place(raw or "")
    name = None if _is_campus_word(norm) else _local_name(norm)
    if train_type == "KTX":
        return ["천안아산"]
    if train_type == "일반열차":
        return [{None: "천안", "천안아산": "아산"}.get(name, name)]
    return {None: ["천안아산", "천안"], "아산": ["천안아산", "아산"]}.get(name, [name])


def _find_stations(raw: str, known: dict[str, str]) -> list[str]:
    norm = normalize_place(raw)
    name = re.sub(r"역$", "", norm)
    if name == norm and name in _CITY_STATIONS:
        return [s for s in _CITY_STATIONS[name] if s in known]
    name = _STATION_ALIASES.get(name, name)
    return [s for s in known if name in (normalize_place(s), normalize_place(re.sub(r"\(.*\)", "", s)))]


def _ask_place(question: str, user_message: str) -> ToolExecutionResult:
    base = user_message.strip()[:240]
    options = ["서울", "대전", "부산", "광주송정"]
    return ToolExecutionResult(
        payload={
            "asked": True,
            "note": (
                "The app already asks the user for the train destination with choices below. "
                "Do NOT call get_train or ask_user again. "
                "Briefly answer only the other already-fetched info (e.g. shuttle) and do not repeat the destination list."
            ),
        },
        clarification={
            "question": question,
            "suggestions": [{"label": o, "prompt": f"{base}\n({o})"} for o in options],
        },
        detail=" · ".join(options),
    )


def _text_only(facts: str, detail: str, fallback: str | None = None) -> ToolExecutionResult:
    return ToolExecutionResult(payload={"info": facts}, detail=detail, facts=facts, fallback_text=fallback or facts)


def _merge(trains: list[Train]) -> list[Train]:
    """용산과 서울처럼 두 역에 다 서는 열차는 먼저 서는 역 뒤에 다음 역을 붙이고, 이어 붙여 다니는 열차는 하나로 묶는다."""
    by_number: dict[tuple[str, int, datetime], Train] = {}
    for train in sorted(trains, key=lambda t: t.arrival):
        key = (train.origin, train.number, train.departure)
        first = by_number.get(key)
        by_number[key] = (
            replace(first, later_stops=(*first.later_stops, (train.destination, train.arrival))) if first else train
        )
    merged: dict[tuple[Any, ...], Train] = {}
    for train in sorted(by_number.values(), key=lambda t: (t.departure, t.arrival, t.number)):
        merged.setdefault((train.origin, train.departure, _stops(train), train.label), train)
    return list(merged.values())


def _stops(train: Train) -> tuple[tuple[str, datetime], ...]:
    return ((train.destination, train.arrival), *train.later_stops)


def _pick(trains: list[Train], *, latest: bool) -> list[Train]:
    """일반 이용자가 탈 열차를 먼저 고르고, 그 전에 떠나는 관광열차가 있으면 함께 보여 준다."""
    regular = [t for t in trains if not t.is_tourist]
    if not regular:
        return trains[-_SHOWN_PER_STATION:] if latest else trains[:_SHOWN_PER_STATION]
    chosen = regular[-_SHOWN_PER_STATION:] if latest else regular[:_SHOWN_PER_STATION]
    first, last = chosen[0].departure, chosen[-1].departure
    return [
        t
        for t in trains
        if t in chosen or (t.is_tourist and (t.departure >= first if latest else t.departure <= last))
    ]


def _line(train: Train, now: datetime, is_today: bool) -> str:
    stops = ", ".join(f"{format_hm(arrival)} {station}" for station, arrival in _stops(train))
    line = f"{format_hm(train.departure)}→{stops} {train.label}"
    if not is_today:
        return line
    left = _minutes_left(train.departure, now)
    return f"{line} {left}분 남음" if left is not None else f"{line} 이미 출발함"


def _card_item(train: Train, now: datetime, is_today: bool) -> dict[str, Any]:
    item: dict[str, Any] = {
        "departureTime": format_hm(train.departure),
        "arrivalTime": format_hm(train.arrival),
        "destination": train.destination,
        "kind": train.label.removesuffix("(관광열차)"),
        "isTourist": train.is_tourist,
    }
    if train.later_stops:
        item["laterStops"] = [{"station": s, "arrivalTime": format_hm(arrival)} for s, arrival in train.later_stops]
    if is_today and (left := _minutes_left(train.departure, now)) is not None:
        item["minutesLeft"] = left
    return item


def _shuttle_connection(
    after: str | None, day: date, earlier: Sequence[ToolExecutionResult]
) -> tuple[str, datetime] | None:
    """같은 질문에서 먼저 찾은 셔틀을 타고 역에 내리는 경우, 그 역과 도착 시각."""
    after_dt = _parse_hhmm_to_dt(day, after or "", train_timetable.KST)
    arrivals = [
        (arrival, str(card["destination"]))
        for result in earlier
        if (card := result.card or {}).get("type") == "shuttle_journey"
        and result.payload.get("date") == day.isoformat()
        and _local_name(normalize_place(card["destination"]))
        for journey in card["journeys"]
        if (arrival := _parse_hhmm_to_dt(day, journey["arrivalTime"], train_timetable.KST))
        and after_dt
        and arrival <= after_dt
    ]
    if not arrivals:
        return None
    arrival, station = max(arrivals)
    return station, arrival


async def run_get_train(
    *,
    args: dict[str, Any],
    user_message: str,
    now: datetime,
    history: str = "",
    earlier: Sequence[ToolExecutionResult] = (),
) -> ToolExecutionResult:
    origin, destination = args.get("origin"), args.get("destination")
    raw_date = str(args.get("date") or "").strip()
    resolved = resolve_korean_date(user_message, now) or (resolve_korean_date(raw_date, now) if raw_date else None)
    target: date = resolved.target_date if resolved else now.date()
    connection = _shuttle_connection(args.get("afterTime"), target, earlier) if _is_local(origin) else None
    if connection:
        origin = connection[0]
    elif _is_local(origin) and not _was_said(origin, f"{history} {user_message}"):
        origin = None
    train_type = said_train_type(args.get("trainType"), f"{history} {user_message}")
    if _is_local(origin) and _is_local(destination) and (
        not (origin and destination) or _local_stations(origin, train_type) == _local_stations(destination, train_type)
    ):
        coming = bool(destination) and not origin
        return _ask_place("어디에서 오는 열차를 볼까요?" if coming else "어디로 가는 열차를 볼까요?", user_message)

    is_today = target == now.date()
    is_dawn = is_today and now.hour < _DAY_START_HOUR
    pick = args.get("pick") if args.get("pick") in ("first", "last") else "next"
    if is_dawn and pick == "last" and resolved is None:
        target -= timedelta(days=1)

    try:
        known = await train_timetable.load_stations()
        ends = []
        for raw in (origin, destination):
            found = _local_stations(raw, train_type) if _is_local(raw) else _find_stations(str(raw), known)
            if not found:
                return _text_only(f"'{raw}'은(는) 기차역 목록에 없음. 시간표를 추측하지 말 것.", f"{raw} · 없는 역",
                                  f"'{raw}' 기차역을 찾지 못했어요. 역 이름을 다시 알려 주세요.")
            ends.append(found)
        origins, destinations = ends
        pairs = [(a, b) for a, b in product(origins, destinations) if a != b]
        days = [target - timedelta(days=1), target] if is_dawn and pick == "next" else [target]
        trains = await train_timetable.load_trains(pairs, days)
    except TrainDataError as exc:
        logger.warning("열차 시간표 조회 실패: %s", exc)
        return ToolExecutionResult(
            payload={"error": "열차 시간표를 지금 받지 못함. 코레일 앱에서 확인하도록 안내할 것."},
            detail="열차 시간표를 받지 못했어요",
        )

    if train_type != "전체":
        trains = [t for t in trains if t.is_ktx == (train_type == "KTX")]
    # "무궁화호 첫차"에 ITX-새마을을 답하지 않게, 이름을 말한 열차만 남긴다. 하나도 없으면 다른 열차를 보여 준다.
    named = [name for name, pattern in NAMED_TRAIN_KINDS.items() if re.search(pattern, user_message.lower())]
    missing_kind = ""
    if named != ["KTX"]:  # KTX만 말하면 위에서 고른 대로 SRT도 함께 보여 준다.
        own_kind = [t for t in trains if any(name in t.label for name in named)]
        missing_kind = "·".join(named) if trains and not own_kind else ""
        trains = own_kind or trains

    def clock(key: str) -> datetime | None:
        dt = _parse_hhmm_to_dt(target, str(args.get(key) or ""), now.tzinfo)
        return dt + timedelta(days=1) if dt and dt.hour < _DAY_START_HOUR and not is_dawn else dt

    after, before, arrive_by = clock("afterTime"), clock("beforeTime"), clock("arriveBy")
    if connection and after:
        after = max(after, connection[1] + timedelta(minutes=_TRANSFER_MINUTES))
    whole_day = _merge(trains)
    if after is not None and (not is_today or after > now):
        items = [t for t in whole_day if t.departure >= after]
    else:
        after = None
        items = whole_day if pick != "next" or not is_today else [t for t in whole_day if t.departure > now]
    if before is not None:
        in_window = [t for t in items if t.departure <= before]
        # '2시쯤'에 모델이 붙인 상한 때문에 하나도 없으면 그다음 열차를 보여 준다.
        if in_window or after is None or parse_shuttle_constraints(user_message, now).before_time:
            items = in_window
        else:
            before = None
    if arrive_by is not None:
        items = [t for t in items if t.arrival <= arrive_by]

    condition = " ".join(
        part
        for part in (
            f"{format_hm(after)} 이후 출발" if after else "",
            f"{format_hm(before)} 이전 출발" if before else "",
            f"{format_hm(arrive_by)}까지 도착" if arrive_by else "",
            {"first": "첫차", "last": "막차"}.get(pick, ""),
        )
        if part
    )
    day_label = f"{target.isoformat()}({weekday_korean(target.weekday())})"
    kind_label = {"KTX": "KTX", "일반열차": "일반열차"}.get(train_type, "열차")
    route = f"{'·'.join(origins)}→{'·'.join(destinations)}"
    head = f"{day_label} {route} {kind_label}" + (f", {condition}" if condition else "")
    if missing_kind:
        head += f" ({missing_kind} 열차는 이 구간에 없어 다른 열차를 보여 줌. 없다고 먼저 말할 것)"
    if connection:
        head += f" (셔틀이 {format_hm(connection[1])}에 도착해 갈아타는 시간 {_TRANSFER_MINUTES}분을 둠)"

    if not items:
        if not whole_day:
            reason = (
                "시간표가 아직 공개되지 않았을 수 있음"
                if (target - now.date()).days > _PUBLISHED_DAYS
                else "바로 가는 열차가 없음(갈아타는 방법은 알 수 없음)"
            )
        elif is_today and all(t.departure <= now for t in whole_day):
            reason = f"오늘 열차는 모두 출발함. 막차는 {format_hm(whole_day[-1].departure)}였음"
        else:
            reason = (
                f"조건에 맞는 열차가 없음. 이날 첫차 {format_hm(whole_day[0].departure)}, "
                f"막차 {format_hm(whole_day[-1].departure)}"
            )
        return _text_only(
            f"{head}: {reason}", f"{route} · 조건 일치 없음", f"{route} 구간에 조건에 맞는 열차가 없어요. {_CHECK_KORAIL}"
        )

    groups, readable, stations = [], [], []
    turn = {"first": "첫", "last": "마지막"}.get(pick, "다음")
    for station in origins:
        own = [t for t in items if t.origin == station]
        if not own:
            continue
        regular = [t for t in own if not t.is_tourist] or own
        if pick != "next":
            shown = regular[:1] if pick == "first" else regular[-1:]
        elif arrive_by is not None:
            shown = _pick(own, latest=True)[::-1]  # 늦게 떠나도 되는 열차부터
        else:
            shown = _pick(own, latest=False)
        all_day = [t for t in whole_day if t.origin == station]
        summary = (
            f" (이날 {len(all_day)}편, 첫차 {format_hm(all_day[0].departure)}, 막차 {format_hm(all_day[-1].departure)})"
            if len(own) > len(shown) and pick == "next" and len(days) == 1
            else ""
        )
        groups.append(f"{station}역{summary}\n" + "\n".join(_line(train, now, is_today) for train in shown))
        best = next((train for train in shown if not train.is_tourist), shown[0])
        arrivals = ", ".join(f"{format_hm(arrival)} {stop} 도착" for stop, arrival in _stops(best))
        readable.append(
            f"{station}역 {turn} 열차는 {format_hm(best.departure)} 출발({arrivals}, {best.label})이에요."
        )
        stations.append({"station": station, "trains": [_card_item(train, now, is_today) for train in shown]})

    rules = [_ANSWER_RULE]
    if any(train["isTourist"] for station in stations for train in station["trains"]):
        rules.append("관광열차보다 일반 열차를 먼저 말할 것.")
    if connection:
        rules.append(f"마지막에 '{_SHUTTLE_MAY_BE_LATE}'를 덧붙일 것.")
        readable.append(_SHUTTLE_MAY_BE_LATE)
    card: dict[str, Any] = {
        "type": "train",
        "trainType": train_type,
        "dateLabel": format_date_label(target, now),
        "destinations": destinations,
        "intent": pick,
        "stations": stations,
    }
    if connection:
        card |= {"shuttleArrival": format_hm(connection[1]), "transferMinutes": _TRANSFER_MINUTES}
    elif after:
        card["afterTime"] = format_hm(after)
    if arrive_by:
        card["arriveBy"] = format_hm(arrive_by)

    first, count = stations[0]["trains"][0], sum(len(station["trains"]) for station in stations)
    facts = f"{head}:\n" + "\n".join(groups) + "\n" + " ".join(rules)
    return ToolExecutionResult(
        payload={"info": facts} | ({"missingKind": missing_kind} if missing_kind else {}),
        card=card,
        detail=f"{route} · {first['departureTime']}→{first['arrivalTime']}" + (f" 등 {count}편" if count > 1 else ""),
        facts=facts,
        fallback_text="\n".join(readable),
    )


def verify_train_answer(
    answer: str, trains: list[ToolExecutionResult], others: list[ToolExecutionResult]
) -> tuple[str, bool, str | None]:
    """함께 조회한 결과 어디에도 없는 시각을 말하면 조회 결과로 바꾼다."""
    allowed = clocks_in_results([*trains, *others])
    # 조건을 바꿔 다시 찾았으면 마지막 결과만 쓴다.
    latest_cards = {r.card.get("type"): r.card for r in others if r.card}
    fallback = [_format_grounded_card_answer(card) for card in latest_cards.values()] + [r.fallback_text for r in trains]
    fallback_text = "\n\n".join(part for part in fallback if part)
    if not answer:
        return fallback_text, False, None
    for raw, candidates in extract_clock_candidates(answer):
        if not candidates & allowed:
            return fallback_text, True, f"조회 결과에 없는 시각({raw})"
    return answer, False, None
