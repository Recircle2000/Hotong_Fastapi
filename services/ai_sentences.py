"""셔틀·지하철·기차 시간표 답을 AI 없이 정해진 문장으로 쓴다.

탈 차의 시각만 물은 질문에만 쓴다. 평범하지 않은 결과(실시간 도착 정보, 이미 떠난 차 등)는
None을 돌려줘 모델이 쓰게 한다.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from services.ai_time_parser import format_date_label
from services.ai_tools import ToolExecutionResult


_SOON_MINUTES = 60
_OPEN_LETTERS = set("aeiouxtg")  # KTX, SRT처럼 받침 없이 읽는 끝 글자


def write_ride_answer(
    result: ToolExecutionResult, now: datetime, *, is_follow_up: bool = False, follows_shown: bool = False
) -> str | None:
    """시간표 카드로 답변 문장을 만든다. 정해진 문장으로 답하기 어려우면 None.

    이어지는 질문은 앞 대화의 조건을 잘못 이어받았을 때 바로 보이도록 오늘이어도 날짜를 말한다.
    """
    card = {**(result.card or {}), "saysToday": is_follow_up, "followsShown": follows_shown}
    payload = result.payload
    ctype = card.get("type")
    if ctype == "shuttle_journey":
        return _shuttle(card, payload, card["journeys"], f"{card['origin']}에서 {card['destination']} 가는")
    if ctype == "shuttle_departures":
        return _shuttle(card, payload, card["departures"], f"{card['campus']}캠퍼스에서 출발하는")
    if ctype == "subway":
        return _subway(card, payload, now)
    # 말한 종류의 열차가 없다는 설명은 모델이 쓴다.
    return _train(card) if ctype == "train" and not payload.get("missingKind") else None


def _particle(word: str, closed: str, open_: str) -> str:
    """받침이 있으면 closed를, 없으면 open_을 붙인다."""
    last = re.sub(r"[^0-9A-Za-z가-힣]", "", word)[-1:]
    is_open = (ord(last) - ord("가")) % 28 == 0 if "가" <= last <= "힣" else last.lower() in _OPEN_LETTERS
    return word + (open_ if is_open else closed)


def _day_words(label: str) -> tuple[bool, str]:
    """카드의 날짜 표시에서 (오늘인지, 문장에 쓸 말)을 읽는다. '내일 · 12월 29일(화)' → (False, '내일')"""
    word = label.split(" · ")[0]
    return word == "오늘", word


def _when(card: dict[str, Any], is_today: bool, day_word: str) -> str:
    """문장 맨 앞의 날짜와 시각 조건. 예: '내일 15:00 이후 '. 첫 질문이면 오늘은 말하지 않는다."""
    # 방금 보여 준 차의 다음 차는 서버가 정한 기준 시각을 말할 필요가 없다.
    no_after = card.get("intent") in ("first", "last") or card.get("followsShown")
    after = f"{card['afterTime']} 이후" if card.get("afterTime") and not no_after else ""
    return "".join(f"{part} " for part in (_day(card, is_today, day_word), after) if part)


def _day(card: dict[str, Any], is_today: bool, day_word: str) -> str:
    return "" if is_today and not card.get("saysToday") else day_word


def _which(card: dict[str, Any], noun: str, is_today: bool) -> str:
    """어떤 차인지 가리키는 주어. 예: '막차는', '첫 셔틀은', '다음 열차는'."""
    edge = {"first": "첫차는", "last": "막차는"}.get(str(card.get("intent")))
    if edge:
        return edge
    is_next = card.get("followsShown") or (is_today and not card.get("afterTime"))
    return f"{'다음' if is_next else '첫'} {_particle(noun, '은', '는')}"


def _soon(ride: dict[str, Any]) -> str:
    left = ride.get("minutesLeft")
    return f" {left}분 남았어요." if left is not None and left <= _SOON_MINUTES else ""


def _shuttle(card: dict[str, Any], payload: dict[str, Any], rides: list[dict[str, Any]], route: str) -> str | None:
    is_today, day_word = _day_words(card["dateLabel"])
    if not rides:
        return _no_shuttle(card, payload, route, is_today, day_word)
    ride = rides[0]
    if is_today and ride.get("minutesLeft") is None:
        return None  # 오늘 첫차나 막차가 이미 떠났다.
    day = f"{_day(card, is_today, day_word)} ".lstrip()
    leave, arrive = ride["departureTime"], ride.get("arrivalTime")
    if card.get("arriveBy"):
        if not arrive:
            return None
        return (
            f"{day}{card['arriveBy']}까지 {card['destination']}에 도착하려면 {card['origin']}에서 "
            f"늦어도 {leave} 셔틀을 타야 해요. {arrive}에 도착해요.{_soon(ride)}"
        )
    end = f"{leave}에 출발해 {arrive}에 도착해요." if arrive else f"{leave}에 떠나는 {ride['routeName']} 노선이에요."
    last = " 이 셔틀이 막차예요." if ride.get("isLastBus") and card.get("intent") != "last" else ""
    noun = "셔틀 " if card.get("intent") in ("first", "last") else ""
    return f"{_when(card, is_today, day_word)}{route} {noun}{_which(card, '셔틀', is_today)} {end}{_soon(ride)}{last}"


def _no_shuttle(
    card: dict[str, Any], payload: dict[str, Any], route: str, is_today: bool, day_word: str
) -> str | None:
    last = card.get("lastDeparture")
    if not last:
        why = f"{_particle(payload['dayKind'], '이라', '라')} " if payload.get("dayKind") else ""
        return f"{_particle(day_word, '은', '는')} {why}{route} 셔틀이 없어요."
    if card.get("arriveBy"):
        return f"{day_word} {card['arriveBy']}까지 {card['destination']}에 도착하는 셔틀은 없어요."
    if card.get("afterTime"):
        return f"{day_word} {card['afterTime']} 이후에는 {route} 셔틀이 없어요. 막차는 {last}에 출발해요."
    return f"오늘 {route} 셔틀은 모두 끝났어요. 막차는 {last}이었어요." if is_today else None


def _subway(card: dict[str, Any], payload: dict[str, Any], now: datetime) -> str | None:
    if payload.get("realtimeArrivals"):
        return None
    target = date.fromisoformat(payload["date"][:10]) if payload.get("date") else now.date()
    is_today, day_word = _day_words(format_date_label(target, now))
    trains = [(direction, items[0]) for direction, items in card["trainsByDirection"].items() if items]
    if not trains or (is_today and any(train.get("minutesLeft") is None for _, train in trains)):
        return None
    rides = [
        f"{train['departureTime']} {train['destination']}행{' 급행' if train.get('isExpress') else ''}"
        for _, train in trains
    ]
    station = f"{'천안아산역과 이어진 ' if payload.get('note') else ''}{card['stationName']}역"
    lead = f"{_when(card, is_today, day_word)}{station}"
    which = _which(card, "열차", is_today)
    if len(trains) == 1:
        answer = f"{lead} {trains[0][0]} {which} {rides[0]}이에요.{_soon(trains[0][1])}"
    else:
        answer = f"{lead} {which} {', '.join(f'{d}은 {ride}' for (d, _), ride in zip(trains, rides))}이에요."
    if card["dayType"] == "주말" and target.weekday() < 5:
        answer += " 공휴일이라 주말 시간표로 운행해요."
    return answer


def _train(card: dict[str, Any]) -> str | None:
    is_today, day_word = _day_words(card["dateLabel"])
    rides = []
    for group in card["stations"]:
        train = next((t for t in group["trains"] if not t["isTourist"]), None)
        if train is None or (is_today and train.get("minutesLeft") is None):
            return None
        rides.append((f"{group['station']}역에서", train))
    day = f"{_day(card, is_today, day_word)} ".lstrip()
    when = _when(card, is_today, day_word)
    which = _which(card, "열차", is_today)

    def stops(train: dict[str, Any], join: str) -> str:
        later = [(stop["station"], stop["arrivalTime"]) for stop in train.get("laterStops") or []]
        return ", ".join(f"{name}{join}{arrival}" for name, arrival in [(train["destination"], train["arrivalTime"]), *later])

    if len(rides) == 1:
        place, train = rides[0]
        ride = f"{train['departureTime']} {train['kind']}"
        if card.get("arriveBy"):
            head = f"{day}{card['arriveBy']}까지 도착하려면 {place} 늦어도 {_particle(ride, '을', '를')} 타야 해요."
        else:
            head = f"{when}{place} {which} {_particle(ride, '이에요', '예요')}."
        return f"{head} {stops(train, '에 ')} 도착해요.{_soon(train)}"
    listed = [f"{place} {t['departureTime']} {t['kind']}({stops(t, ' ')} 도착)" for place, t in rides]
    if card.get("arriveBy"):
        return f"{day}{card['arriveBy']}까지 도착하려면 늦어도 {' 또는 '.join(listed)}을 타야 해요."
    return f"{when}{which} {', '.join(listed)}이에요."
