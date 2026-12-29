"""질문을 Gemini Decision 2로 이해해 조회 조건으로 바꾼다. 이어지는 질문이면 최근 대화를 함께 보낸다.

Decision 2는 글을 쓰지 않고 정해 둔 보기 중 하나와 확신도만 돌려주는 싼 모델이다.
확신이 낮거나, 보기에 없는 장소·날짜이거나, 두 가지를 함께 물었으면 넘기고(None) 기존 Gemini가 처음부터 답한다.
AI_DECISION_CREDENTIALS_B64나 AI_DECISION_CREDENTIALS_FILE이 없으면 쓰지 않는다. 이 API는 API 키가 아니라 서비스 계정으로만 부를 수 있다.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from schemas.ai import AiHistoryMessage
from services.ai_gemini import NEEDS_MORE_ARG, TAXI_PARTY_TOOL
from services.ai_time_parser import (
    CLOCK_PATTERN,
    format_date_label,
    format_hm,
    parse_shuttle_constraints,
    resolve_korean_date,
    weekday_korean,
)
from services.ai_tools import extract_clock_candidates
from services.ai_train import NAMED_TRAIN_KINDS, TRAIN_TOOL, said_train_type


logger = logging.getLogger(__name__)

DECISION_MODEL = "gemini-decision-2"
MIN_CONFIDENCE = 0.7
HIGH_PICK_CONFIDENCE = 0.85
UNCLEAR_CONFIDENCE = 0.85
OFF_TOPIC_CONFIDENCE = 0.90
OFF_TOPIC_TOOL = "off_topic"
OFF_TOPIC_ANSWER = (
    "저는 호서대학교 셔틀·시내버스·지하철·기차·날씨·공지·캠퍼스 안내를 도와드리는 호통 AI예요. "
    "학교 교통이나 생활 관련 질문을 해주세요!"
)

_URL = "https://aiplatform.googleapis.com/v1beta1/projects/{project}/locations/global/decisions"
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_TIMEOUT = httpx.Timeout(5.0, connect=2.0)
_PAUSE_SECONDS = 60  # 연속 장애가 나면 질문마다 기다리지 않도록 잠시 부르지 않는다.
_MAX_CONSECUTIVE_FAILURES = 3

_PLACES = {
    "asan_campus": "아산캠퍼스, 아캠, 본캠",
    "cheonan_campus": "천안캠퍼스, 천캠",
    "campus": "캠퍼스 이름 없이 학교, 기숙사, 긱사, 정문",
    "cheonan_asan": "천안아산역, KTX역, 천아역, 케텍스역",
    "asan_station": "아산역",
    "cheonan": "천안역",
    "terminal": "천안터미널, 터미널, 야우리, 신세계, 신부동, 버터",
    "seoul": "서울, 서울역, 용산",
    "elsewhere": "위에 없는 다른 장소",
    "unsaid": "질문에 말하지 않음",
}
_PLACE_NAMES = {
    "asan_campus": "아산캠퍼스",
    "cheonan_campus": "천안캠퍼스",
    "cheonan_asan": "천안아산역",
    "asan_station": "아산역",
    "cheonan": "천안역",
    "terminal": "천안터미널",
}
_CAMPUSES = ("asan_campus", "cheonan_campus", "campus")
_WEATHER_AREAS = {
    "asan_campus": "아산",
    "asan_station": "아산",
    "cheonan_asan": "아산",
    "cheonan_campus": "천안",
    "cheonan": "천안",
    "terminal": "천안",
}
_LINE1_STATIONS = {"cheonan": "천안", "cheonan_asan": "천안아산역", "asan_station": "아산"}


def _choice(instructions: str, criteria: dict[str, str]) -> dict[str, Any]:
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


def _hour_name(hour: int) -> str:
    period = "새벽" if hour < 6 else "오전·아침" if hour < 12 else "낮" if hour == 12 else "오후" if hour < 18 else "저녁·밤"
    return f"{period} {(hour - 1) % 12 + 1}시"


_HOURS = {f"h{hour:02d}": _hour_name(hour) for hour in range(24)} | {"unsaid": "시각을 말하지 않음"}

_QUESTIONS: dict[str, dict[str, Any]] = {
    "kind": _choice(
        "이용자가 가장 알고 싶어 하는 정보는 무엇인가?",
        {
            "shuttle": "특정 날짜·시간의 학교 셔틀버스 시간표·첫차·막차·운행 여부. 언제 끊기는지·지금 탈 수 있는지도 이것. 방학·주말 같은 일반 운행 방침은 guide",
            "city_bus": "24번, 81번, 1000번, 순환5번 같은 시내버스의 시간이나 현재 위치. 요금·소요시간 비교는 guide",
            "subway": "1호선 지하철·전철 시간, 상행·하행 열차",
            "train": "KTX, SRT, 무궁화호, ITX 같은 기차·열차 시간",
            "weather": "날씨, 기온, 비, 눈, 우산, 미세먼지, 옷차림, 더운지·추운지",
            "notice_latest": "주제를 말하지 않고 최근이나 새로 올라온 공지",
            "notice_topic": "셔틀·학사·장학 등 특정 주제의 공지",
            "guide": "요금, 타는 방법, 정류장 위치, 분실물, 연락처, 학사일정, 방학·주말 운행 방침, 교통카드·결제, 택시팟 사용법, 시내버스 소요시간 같은 안내. "
            "셔틀·버스·택시팟이라는 말이 있어도 시간·모집이 아니라 요금·분실물·방침·사용법·위치를 물으면 이것",
            "taxi": "택시를 같이 탈 사람이나 택시팟을 찾거나 만들기. 사용법·규칙 질문은 guide",
            "unclear": "교통수단을 말하지 않아 셔틀·버스·지하철·기차 중 무엇인지 알 수 없음",
            "other": "호서대 교통·날씨·공지·학교생활과 전혀 상관없는 잡담이나 외부 질문",
        },
    ),
    "two": {
        "type": "noul",
        "instructions": "이용자가 이번 질문에서 서로 다른 두 가지 주제(예: 날씨와 셔틀, 셔틀과 기차 환승)를 동시에 물었는가? 하나의 질문만 했으면 아니오",
    },
    "ask": _choice(
        "질문에 어떤 답을 해야 하는가?",
        {
            "ride": "탈 차가 언제 있는지 시각이나 현재 위치를 알려 주기. 있는지, 언제 오는지, 몇 시 차를 타야 하는지, 첫차·막차, "
            "언제 끊기는지, 지금 탈 수 있는지, 지각 안 하려면 몇 시 차인지, 어디야·어디쯤 왔는지",
            "other": "시각·위치가 아닌 답. 걸리는 시간, 이유, 비교, 추천, 대수, 그날 운행하는지, 요금, 방법, 정류장 위치, 날씨 등",
        },
    ),
    "origin": _choice("이용자가 출발하거나 타는 곳으로 말한 장소는?", _PLACES),
    "destination": _choice("이용자가 가려는 곳, 도착하는 곳으로 말한 장소는?", _PLACES),
    "day": _choice(
        "이용자가 말한 날짜는?",
        {
            "today": "오늘, 지금이거나 날짜를 말하지 않음",
            "tomorrow": "내일, 낼, 담날",
            "after_tomorrow": "모레, 낼모레",
            "other": "요일(금욜 등), 주말, 다음 주, 몇 월 며칠 같은 그 밖의 날짜",
        },
    ),
    "time_role": _choice(
        "질문에 나온 시각은 어떤 뜻인가?",
        {
            "depart": "그 시각 무렵이나 이후에 출발",
            "before": "그 시각보다 전에 출발",
            "arrive": "그 시각까지 도착",
            "none": "시각을 말하지 않음",
        },
    ),
    "pick": _choice(
        "첫차나 막차를 물었는가?",
        {
            "first": "그날의 첫차, 제일 빠른 차, 제일 먼저 출발하는 차 ('N시 이후 첫 셔틀'처럼 특정 시각 뒤의 차는 next)",
            "last": "그날의 막차, 마지막 차, 언제 끊기는지, 몇 시까지 있는지",
            "next": "둘 다 아님",
        },
    ),
    "minute": _choice(
        "이용자가 말한 시각의 '분'은?",
        {
            "m00": "정각이거나 분을 말하지 않음",
            **{f"m{minute}": f"{minute}분" for minute in (10, 15, 20)},
            "m30": "30분, 반",
            **{f"m{minute}": f"{minute}분" for minute in (40, 45, 50)},
            "other": "그 밖의 분",
        },
    ),
    "topic": _choice(
        "안내를 물었다면 어떤 주제인가?",
        {
            "shuttle_stations": "셔틀을 어디서 타는지, 정류장 위치",
            "shuttle_fare": "셔틀 요금",
            "boarding_rules": "셔틀을 타는 방법, 결제 수단, 탈 수 있는 사람",
            "academic_calendar": "개강, 종강, 수강신청 같은 학사일정",
            "shuttle_policy": "주말·방학 운행 방침, 통학버스",
            "city_bus_guide": "어느 시내버스를 타는지, 시내버스 요금과 걸리는 시간",
            "transfer_guide": "캠퍼스 사이 이동, 다른 교통수단으로 갈아타기",
            "app_guide": "앱 설정과 사용법, 택시팟 이용 방법",
            "lost_contact": "분실물, 전화번호, 오류 신고",
            "other": "안내를 묻지 않았거나 위에 없는 주제",
        },
    ),
}

# 이어지는 질문에서는 말하지 않은 조건을 앞 대화에서 이어받는다.
_INHERITED_KEYS = ("origin", "destination", "day", "time_role", "pick", "hour", "minute")
_TIME_KEYS = ("time_role", "hour", "minute")
_CLOCK_WORD_HINT = re.compile(r"정오|자정")
_INHERIT = " 이번 질문에서 바꾸지 않은 조건은 이전 대화의 것을 그대로 고른다."
_LINK_QUESTION = _choice(
    "이번 질문은 이전 답과 어떻게 이어지는가?",
    {
        "after_shown": "방금 알려 준 차의 다음 차를 물음",
        "before_shown": "방금 알려 준 차보다 먼저 떠나는 차를 물음",
        "connect": "방금 알려 준 차에서 내려 다른 차로 갈아탐",
        "change": "조건 일부만 바꿔 다시 물음",
        "new": "새로운 주제이거나 이어지지 않음",
    },
)
_HISTORY_MESSAGES = 6  # 대화 3번. 바로 앞 대화만 보내면 앞선 주제로 돌아가는 질문을 틀린다.

# 종류마다 답에 실제로 쓰는 항목만 확신도를 본다.
_RIDE_KEYS = ("kind", "two", "origin", "destination", "day", "time_role", "pick")
_USED_KEYS = {
    "shuttle": _RIDE_KEYS,
    "city_bus": _RIDE_KEYS,
    "subway": _RIDE_KEYS,
    "train": _RIDE_KEYS,
    "taxi": _RIDE_KEYS,
    "weather": ("kind", "two", "origin", "destination", "day"),
    "notice_latest": ("kind", "two"),
    "guide": ("kind", "two", "topic"),
}

# 시각 대신 시간대만 말한 표현. 셔틀·열차를 몇 시부터 볼지는 기존 Gemini가 정한다.
_VAGUE_TIME = re.compile(
    r"오전|오후|아침|점심|낮|저녁|밤|새벽|퇴근|하교|등교|이따|나중|늦게|일찍|수업|공강|강의|끝나고|끝나면|마치고"
)
_RIGHT_NOW = re.compile(r"지금|바로|당장|현재")
_CHEONAN_ROUTE = re.compile(r"(?<!\d)(?:24|81)\s*번")
# 열차 종류를 고른 말. 그냥 "기차"는 앞에서 말한 종류를 바꾸지 않는다.
_TRAIN_KIND_WORDS = re.compile(r"일반\s*(?:열차|기차)|ktx|srt|itx|케텍스|케이티엑스|무궁화|새마을|누리로", re.IGNORECASE)
_FIRST_USER_WORD = re.compile(r"첫차|첫\s*(?:차|셔틀|버스|지하철|전철|열차)|제일\s*빠른|제일\s*먼저")
_ORIGIN_MARKER = re.compile(r"에서|출발")
# 호서대(아산·천안) 외의 지역 날씨는 Decision 2가 origin/destination에 넣지 않을 수 있어 3.1에 넘긴다.
_OTHER_WEATHER_AREA = re.compile(
    r"서울|용산|인천|대전|대구|부산|광주|울산|세종|제주|수원|평택|청주|강남|홍대|춘천|강릉|전주|여수|"
    r"경기|강원|충북|전북|전남|경북|경남"
)
_OTHER_THAN_SHOWN = re.compile(r"다른|말고|빼고|아무|모든|전체")
_ASAN_ROUTE = re.compile(r"순환\s*5|(?<!\d)(?:1000|810|820|821|822)\s*번")
# 학교·교통 관련 단어가 하나라도 있으면 other(범위 외)로 바로 끊지 않고 기존 Gemini가 판단한다.
_DOMAIN_HINT = re.compile(
    r"호서|호통|아캠|천캠|아산|천안|캠퍼스|학교|기숙사|긱사|셔틀|버스|지하철|전철|1호선|"
    r"기차|열차|ktx|srt|itx|무궁화|새마을|누리로|택시|택팟|날씨|기온|온도|우산|공지|"
    r"정류장|요금|분실물|학사|개강|종강|수강|통학|야우리|터미널|천아역|케텍스|"
    r"휴강|통금|학생증|성적|학점|등록금|장학|도서관|열람실|교수|복학|휴학|학식|세탁기",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RoutedQuestion:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    # 탈 차의 시각만 물어서 서버가 정해진 문장으로 답해도 되는 질문인지.
    asks_ride_time: bool = False
    # 도구가 읽을 질문. 도구는 날짜·첫차·막차를 질문 글자에서 읽으므로 이어받은 조건을 덧붙인다. 비면 원문을 쓴다.
    tool_message: str = ""
    # 방금 보여 준 차의 다음 차를 물었는지.
    follows_shown: bool = False
    # 다음 차(next)·첫차(first)·막차(last)
    pick: str = "next"
    # 도구 조회·모델 호출 없이 바로 내려줄 고정 답변 (범위 외 질문 등)
    direct_answer: str | None = None


@dataclass(frozen=True)
class DecisionResult:
    routed: RoutedQuestion | None = None
    input_tokens: int = 0
    answers: dict[str, Any] = field(default_factory=dict)


class _Answers:
    """확신도를 넘긴 답만 꺼내 준다. 못 넘긴 항목은 None."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self._raw = raw

    def confidence(self, key: str) -> float:
        return float((self._raw.get(key) or {}).get("confidence") or 0)

    def __getitem__(self, key: str) -> str | None:
        answer = self._raw.get(key) or {}
        if self.confidence(key) < MIN_CONFIDENCE:
            return None
        if key == "two":
            return "yes" if float(answer.get("noul") or 0) >= 0.5 else "no"
        return answer.get("choice")

    def guess(self, key: str) -> str | None:
        """확신도와 상관없이 고른 답."""
        return (self._raw.get(key) or {}).get("choice")


@dataclass(frozen=True)
class _Conversation:
    """이번 질문과 앞 대화. 모델이 고른 보기를 실제 말(역 이름·열차 종류·날짜)로 되돌릴 때 쓴다."""

    message: str
    history: Sequence[AiHistoryMessage] = ()
    recent_context: str = ""

    def latest_said(self, pattern: str | re.Pattern[str]) -> str:
        """이용자가 그 말을 한 가장 최근 질문. 없으면 빈 문자열."""
        said = [self.message, *(h.text for h in reversed(self.history) if h.role == "user")]
        return next((text for text in said if re.search(pattern, text)), "")

    def shown_departure(self, label: str) -> str | None:
        """방금 답한 차의 출발 시각. 여러 차를 답했거나 어느 카드인지 모르면 None."""
        if not self.history or self.history[-1].role != "assistant":
            return None
        answered = {c for _, clocks in extract_clock_candidates(self.history[-1].text) for c in clocks}
        shown = []
        for card in self.recent_context.split(" | "):
            if not card.startswith(f"{label} "):
                continue
            rides = card.split("): ", 1)[-1]
            departures = re.findall(r"(?<![→\d])\d{2}:\d{2}(?=[→(])", rides)
            # 셔틀 카드의 두 번째 시각은 이미 다음 셔틀이고, 지하철·기차는 다른 방향이나 다른 역의 차다.
            shown.append(departures[:1] if label == "셔틀" else departures)
        matched = [times for times in shown if times and times[0] in answered]
        return matched[0][0] if len(matched) == 1 and len(matched[0]) == 1 else None


def route_question(
    raw_answers: dict[str, Any],
    *,
    message: str,
    campus: str,
    now: datetime,
    history: Sequence[AiHistoryMessage] = (),
    recent_context: str = "",
    allow_ask: bool = False,
    allow_local_lookup: bool = False,
    allow_taxi_lookup: bool = False,
) -> RoutedQuestion | None:
    """보기에서 고른 답을 도구와 조회 조건으로 바꾼다. 하나라도 애매하면 None."""
    a = _Answers(raw_answers)
    talk = _Conversation(message, history, recent_context)
    kind = a["kind"]
    if kind == "unclear":
        # "막차 몇 시야?"처럼 수단이 빠진 질문은 two 확신도가 낮게 나올 수 있어 noul < 0.5만 본다.
        two_noul = float((raw_answers.get("two") or {}).get("noul") or 0)
        if not history and allow_ask and a.confidence("kind") >= UNCLEAR_CONFIDENCE and two_noul < 0.5:
            return RoutedQuestion(
                "ask_user",
                {
                    "question": "어떤 교통수단을 찾으시나요?",
                    "options": ["셔틀", "시내버스", "1호선 지하철", "기차"],
                },
            )
        return None
    if a["two"] != "no":
        return None
    if kind == "other":
        if not history and a.confidence("kind") >= OFF_TOPIC_CONFIDENCE and not _DOMAIN_HINT.search(message):
            return RoutedQuestion(OFF_TOPIC_TOOL, direct_answer=OFF_TOPIC_ANSWER)
        return None
    if kind not in _USED_KEYS:
        return None
    if history and kind == "weather":
        return _route_follow_up_weather(a, talk, now)
    constraints = parse_shuttle_constraints(message, now)
    said_pick = constraints.intent if constraints.intent in ("first", "last") else None
    # 막차라고 말했으면 '방금 보여 준 차의 다음 차'로 읽혀도 막차를 찾는다.
    follows_shown = bool(history) and a["link"] == "after_shown" and said_pick is None
    used = set(_USED_KEYS[kind])
    no_clock = constraints.offset_minutes is None and not CLOCK_PATTERN.search(message)
    if (
        (not history and "time_role" not in raw_answers)
        or (no_clock and ((history and follows_shown) or said_pick or a["pick"] in ("first", "last")))
    ):
        used.discard("time_role")  # 시각 질문을 생략했거나 첫차·막차·다음 차 질문이면 time_role이 없어도 된다.
    if any(a[key] is None for key in used):
        return None

    if kind == "notice_latest":
        return _routed("get_notices")
    if kind == "guide":
        # 통학버스 이야기를 하다가 "얼마야?"라고 물으면 셔틀 요금으로 답하기 쉽다.
        return None if history and talk.latest_said("통학") else _route_guide(a)

    day = _resolve_day(a["day"], constraints, talk, now)
    if day is None:
        return None
    places = {}
    for key in ("origin", "destination"):
        if a[key] == "elsewhere":
            return None
        places[key] = f"{campus}캠퍼스" if a[key] == "campus" else _PLACE_NAMES.get(a[key])

    if kind == "weather":
        if _OTHER_WEATHER_AREA.search(message):
            return None
        said = [key for key in (a["origin"], a["destination"]) if key != "unsaid"]
        allowed_weather_places = (*_CAMPUSES, *_WEATHER_AREAS)
        if any(key not in allowed_weather_places for key in said):
            return None
        clocks = list(CLOCK_PATTERN.finditer(message))
        clock = _clock(a, now) if clocks else None
        if len(clocks) > 1 or (clocks and clock is None):
            return None
        # 날씨 지역은 출발지도 도착지도 아니라서 "말하지 않음"으로 읽힐 때가 있다. 질문에 쓴 지역과 역 이름을 함께 본다.
        mapped_areas = [_WEATHER_AREAS[key] for key in said if key in _WEATHER_AREAS]
        areas = {*_said_areas(message), *mapped_areas}
        if len(areas) > 1:
            return None
        return _routed("get_weather", campus=next(iter(areas), None), date=day, time=clock)

    if places["origin"] and places["origin"] == places["destination"]:
        # 장소를 하나만 말하면 출발지와 도착지를 모두 그곳으로 고를 때가 있다.
        if kind == "taxi":
            places["destination"] = None
        elif kind in ("subway", "train") and a["origin"] in _LINE1_STATIONS:
            places["destination"] = None
        elif kind == "shuttle" and a["origin"] not in _CAMPUSES and not _ORIGIN_MARKER.search(message):
            places["origin"] = None
        else:
            return None
    if constraints.intent == "list":
        return None

    pick = a["pick"]
    # 이전 챗봇 답의 "15:00 이후 첫 셔틀"을 첫차로 잘못 이어받은 경우, 시각이 살아 있고 이용자가 첫차를 말한 적 없으면 next로 복원한다.
    if (
        history
        and pick == "first"
        and said_pick is None
        and a["time_role"] in ("depart", "before", "arrive")
        and a["hour"] not in (None, "unsaid")
        and not talk.latest_said(_FIRST_USER_WORD)
    ):
        pick = "next"
    if history and (a.guess("link") in ("connect", "before_shown") or (a["link"] is None and pick == "next")):
        return None
    if follows_shown:
        label = {"shuttle": "셔틀", "subway": "지하철", "train": "열차"}.get(kind)
        shown = talk.shown_departure(label) if label else None
        # 자정 무렵은 어느 날의 운행인지 갈려서 넘긴다.
        if shown is None or not "04:00" <= shown < "23:59" or CLOCK_PATTERN.search(message):
            return None
        pick = "next"
        after = format_hm(datetime.strptime(shown, "%H:%M") + timedelta(minutes=1))
        # 그사이 다음 차 시각도 지났으면 지금부터 찾는다.
        is_past = day == now.date().isoformat() and after <= format_hm(now)
        times: dict[str, str] | None = {} if is_past else {"afterTime": after}
    else:
        times = _resolve_times(a, constraints, message, day, now, is_follow_up=bool(history), pick=pick)
    if times is None:
        return None
    # 'N시 전에'는 어느 차를 말해야 할지 갈려서 문장은 모델이 쓴다.
    asks_ride_time = a["ask"] == "ride" and "beforeTime" not in times

    if kind == "taxi":
        if not allow_taxi_lookup or "arriveBy" in times or pick != "next" or "seoul" in (a["origin"], a["destination"]):
            return None
        if "afterTime" in times:
            times["time"] = times.pop("afterTime")
        return _routed(TAXI_PARTY_TOOL, departure=places["origin"], destination=places["destination"], date=day, **times)

    if kind == "city_bus":
        # 시간표나 특정 정류장을 물은 질문은 노선·방향까지 읽어야 해서 기존 Gemini가 맡는다.
        if not (allow_local_lookup and asks_ride_time and a["origin"] == "unsaid" and pick == "next" and not times):
            return None
        if a["destination"] == "seoul" or day != now.date().isoformat():
            return None
        in_cheonan, in_asan = bool(_CHEONAN_ROUTE.search(message)), bool(_ASAN_ROUTE.search(message))
        if history and not (in_cheonan or in_asan):
            return None  # 앞에서 말한 노선을 이어받는지 알 수 없다.
        area = None if in_cheonan == in_asan else "천안" if in_cheonan else "아산"
        # "학교"라고만 말했으면 어느 캠퍼스인지는 앱이 정한다.
        destination = "학교" if a["destination"] == "campus" else places["destination"]
        return _routed("get_city_bus", useCurrentLocation=True, campus=area, destination=destination)

    # 원문에 첫차·막차라고 썼는데 모델이 다르게 골랐으면 넘긴다.
    # 원문에 단어가 없는 간접 표현("언제 끊겨?", "젤 빠른 차")은 확신도가 높을 때만 통과시킨다.
    if kind != "train" or history:
        if said_pick and said_pick != pick:
            return None
        if not said_pick and pick != "next" and not history and a.confidence("pick") < HIGH_PICK_CONFIDENCE:
            return None
    route: RoutedQuestion | None
    if kind == "train":
        route = _route_train(a, talk, places, pick, asks_ride_time, day, times)
    elif kind == "subway":
        route = _route_subway(a, talk, asks_ride_time, day, times)
    elif "seoul" in (a["origin"], a["destination"]):
        return None
    else:
        route = _routed(
            "get_shuttle",
            asks_ride_time,
            origin=places["origin"],
            destination=places["destination"],
            date=day,
            **times,
        )
    if route is None:
        return None
    route = replace(route, pick=pick)
    edge = {"first": "첫차", "last": "막차"}.get(pick, "")
    if not history:
        if edge and not said_pick:
            return replace(route, tool_message=f"{edge} {message}")
        return route
    kinds = " ".join(_said_train_kinds(talk)) if kind == "train" else ""
    tool_message = " ".join(part for part in (day, edge, kinds, message) if part)
    return replace(route, tool_message=tool_message, follows_shown=follows_shown)


_KIND_NAMES = {
    "get_shuttle": "셔틀", "get_city_bus": "시내버스", "get_subway": "지하철", TRAIN_TOOL: "열차",
    TAXI_PARTY_TOOL: "택시팟", "get_weather": "날씨", "get_notices": "최신 공지", "get_campus_guide": "이용 안내",
    "ask_user": "질문 확인", OFF_TOPIC_TOOL: "안내 범위 외",
}


_KIND_TO_TOOL: dict[str, str] = {
    "shuttle": "get_shuttle",
    "city_bus": "get_city_bus",
    "subway": "get_subway",
    "train": TRAIN_TOOL,
    "weather": "get_weather",
    "notice_latest": "get_notices",
    "notice_topic": "get_notices",
    "guide": "get_campus_guide",
    "taxi": TAXI_PARTY_TOOL,
}

# Decision 2가 3.1로 넘길 때 관련 없는 도구 스키마를 빼기 위한 넓은 키워드 매칭.
_TOOL_HINT_PATTERNS: dict[str, re.Pattern[str]] = {
    "get_shuttle": re.compile(r"셔틀|통학|아캠|천캠|캠퍼스|학교|기숙사|긱사|정문|본캠|야우리|터미널"),
    "get_city_bus": re.compile(r"버스|\d+\s*번|순환|시내|정류장"),
    "get_subway": re.compile(r"지하철|전철|1호선|상행|하행|(?<!천안)아산역|천안역|두정|신창|쌍용"),
    TRAIN_TOOL: re.compile(
        r"기차|열차|ktx|케텍스|케이티엑스|srt|itx|무궁화|새마을|누리로|코레일|서울|용산|대전|대구|부산|광주|천안아산|천아역",
        re.IGNORECASE,
    ),
    "get_weather": re.compile(r"날씨|기온|온도|비|눈|우산|더워|추워|맑|흐|미세먼지|패딩|옷|예보"),
    "get_notices": re.compile(r"공지|안내문|학사공지|장학|휴강"),
    "get_campus_guide": re.compile(
        r"요금|얼마|가격|무료|유료|결제|카드|탑승|타는|어디서|정류장|위치|분실|잃어|두고|놓고|"
        r"연락처|전화|학사|개강|종강|수강|방학|주말|빨라|걸려|소요|비교|어떻게|사용법|규칙|방법"
    ),
    TAXI_PARTY_TOOL: re.compile(r"택시|택팟|같이\s*탈|합승"),
}


def suggest_tools_for_gemini(
    raw_answers: dict[str, Any],
    *,
    message: str,
    history: Sequence[AiHistoryMessage] = (),
    recent_context: str = "",
) -> set[str] | None:
    """Decision 2가 3.1로 넘길 때 필요한 도구 집합만 추린다. 애매하면 None(전체 도구 유지)."""
    if not raw_answers:
        return None
    kind_choice = (raw_answers.get("kind") or {}).get("choice")
    if kind_choice in (None, "unclear", "other"):
        return None
    selected: set[str] = set()
    primary = _KIND_TO_TOOL.get(str(kind_choice))
    if primary:
        selected.add(primary)
    full_text = " ".join(
        part for part in (message, *(h.text for h in history[-4:]), recent_context) if part
    )
    for tool_name, pattern in _TOOL_HINT_PATTERNS.items():
        if pattern.search(full_text):
            selected.add(tool_name)
    if not selected or len(selected) >= 6:
        return None
    selected.add("ask_user")
    return selected


def describe_route(routed: RoutedQuestion, now: datetime) -> str:
    """이해한 조건을 생각 과정에 보여 줄 한 줄로 쓴다. 예: '셔틀 · 내일 · 아산캠퍼스 → 천안역 · 막차'"""
    args = routed.args
    kind = args.get("trainType") if args.get("trainType") not in (None, "전체") else _KIND_NAMES.get(routed.tool, "")
    day = format_date_label(date.fromisoformat(args["date"]), now).split(" · ")[0] if args.get("date") else ""
    origin = args.get("origin") or args.get("departure") or args.get("stationName")
    destination = args.get("destination")
    if origin and destination:
        place = f"{origin} → {destination}"
    else:
        place = f"{origin} 출발" if origin and args.get("date") else origin or (f"{destination} 방면" if destination else "")
    campus = f"{args['campus']}캠퍼스" if routed.tool == "get_weather" and args.get("campus") else ""
    direction = args.get("direction") if args.get("direction") != "양방향" else ""
    if routed.follows_shown:
        when = "방금 본 차의 다음 차"
    elif routed.pick != "next":
        when = {"first": "첫차", "last": "막차"}[routed.pick]
    elif args.get("arriveBy"):
        when = f"{args['arriveBy']}까지 도착"
    elif args.get("beforeTime"):
        when = f"{args['beforeTime']} 전"
    else:
        after = args.get("afterTime") or args.get("time")
        when = f"{after} 예보" if after and routed.tool == "get_weather" else f"{after} 이후" if after else ""
    return " · ".join(part for part in (kind, day, campus, place, direction, when) if part)


def _routed(tool: str, asks_ride_time: bool = False, /, **args: Any) -> RoutedQuestion:
    filled = {key: value for key, value in args.items() if value is not None}
    return RoutedQuestion(tool, {**filled, NEEDS_MORE_ARG: False}, asks_ride_time)


def _route_guide(a: _Answers) -> RoutedQuestion | None:
    topic = a["topic"]
    if topic == "other":
        return None
    if topic != "shuttle_stations":
        return _routed("get_campus_guide", topic=topic)
    origin = a["origin"]
    if origin in (None, "campus", "seoul", "elsewhere"):
        return None
    # 타는 곳을 말하지 않고 가는 곳만 말하면("아캠 가는 셔틀 어디서 타?") 그 이름의 정류장을 잘못 보여 줄 수 있다.
    if origin == "unsaid" and a.guess("destination") not in ("unsaid", None):
        return None
    return _routed("get_campus_guide", topic=topic, stationName=_PLACE_NAMES.get(origin))


def _said_areas(message: str) -> list[str]:
    return [area for area, pattern in (("아산", r"아산|아캠"), ("천안", r"천안|천캠")) if re.search(pattern, message)]


def _route_follow_up_weather(a: _Answers, talk: _Conversation, now: datetime) -> RoutedQuestion | None:
    """이어지는 날씨 질문. 앞에서 말한 셔틀의 출발지·도착지를 날씨 지역으로 이어받지 않는다."""
    if a["day"] is None or "elsewhere" in (a.guess("origin"), a.guess("destination")):
        return None
    if _OTHER_WEATHER_AREA.search(talk.message):
        return None
    day = _resolve_day(a["day"], parse_shuttle_constraints(talk.message, now), talk, now)
    clocks = len(list(CLOCK_PATTERN.finditer(talk.message)))
    clock = _clock(a, now) if a["time_role"] not in (None, "none") or clocks else None
    if day is None or clocks > 1 or (clocks and clock is None):
        return None
    said = _said_areas(talk.message)
    if len(said) > 1:
        return None
    shown = re.search(r"(?:^|\| )날씨 (아산|천안)캠퍼스", talk.recent_context)
    campus = said[0] if said else shown.group(1) if shown else None
    return _routed("get_weather", campus=campus, date=day, time=clock)


def _said_train_kinds(talk: _Conversation) -> list[str]:
    """이용자가 이름으로 고른 열차 종류. 이번에 말하지 않았으면 가장 최근에 말한 종류를 이어받는다."""
    text = talk.latest_said(_TRAIN_KIND_WORDS).lower()
    return [name for name, pattern in NAMED_TRAIN_KINDS.items() if re.search(pattern, text)]


def _route_train(
    a: _Answers,
    talk: _Conversation,
    places: dict[str, str | None],
    pick: str,
    asks_ride_time: bool,
    day: str,
    times: dict[str, str],
) -> RoutedQuestion | None:
    if "terminal" in (a["origin"], a["destination"]):
        return None
    said = talk.latest_said(_TRAIN_KIND_WORDS)
    if talk.history and said and _OTHER_THAN_SHOWN.search(talk.message):
        return None  # "다른 기차는?"은 앞에서 말한 종류를 이어받으면 안 된다.
    kinds = [kind for kind in ("KTX", "일반열차") if said_train_type(kind, said) == kind]
    if len(kinds) > 1 and re.search(r"말고|빼고|제외", talk.message):
        return None  # "KTX 말고 무궁화호"처럼 특정 종류를 제외한 질문은 전체로 묶지 않는다.
    ends = {
        key: _seoul_name(talk) if a[key] == "seoul" else None if a[key] in _CAMPUSES else places[key]
        for key in ("origin", "destination")
    }
    return _routed(
        TRAIN_TOOL,
        asks_ride_time,
        origin=ends["origin"],
        destination=ends["destination"],
        trainType=kinds[0] if len(kinds) == 1 else "전체",
        pick=pick,
        date=day,
        **times,
    )


def _route_subway(
    a: _Answers, talk: _Conversation, asks_ride_time: bool, day: str, times: dict[str, str]
) -> RoutedQuestion | None:
    origin, destination = a["origin"], a["destination"]
    if origin in _LINE1_STATIONS and destination == origin:
        destination = "unsaid"
    if "arriveBy" in times or (origin != "unsaid" and origin not in _LINE1_STATIONS):
        return None
    said = set(re.findall(r"상행|하행", talk.message))
    if len(said) == 1:
        direction = said.pop()
    elif destination == "seoul":
        direction = "상행"
    elif destination == "unsaid":
        # 앞에서 "상행"이라고 말했으면 이어받는지, 반대로 바꾸는지 갈린다.
        if talk.history and talk.latest_said(r"상행|하행"):
            return None
        direction = "양방향"
    elif origin in _LINE1_STATIONS and destination in _LINE1_STATIONS:
        if (origin == "cheonan") == (destination == "cheonan"):
            return None
        direction = "하행" if origin == "cheonan" else "상행"
    else:
        return None
    return _routed(
        "get_subway",
        asks_ride_time,
        stationName=_LINE1_STATIONS.get(origin),
        direction=direction,
        date=day,
        **times,
    )


def _seoul_name(talk: _Conversation) -> str:
    """'서울'은 서울역과 용산역을 함께 찾고, 역까지 말하면 그 역만 찾는다."""
    said = talk.latest_said("서울|용산")
    if "용산" in said:
        return "용산역"
    return "서울역" if re.search(r"서울\s*역", said) else "서울"


def _resolve_day(choice: str, constraints: Any, talk: _Conversation, now: datetime) -> str | None:
    """날짜는 서버가 계산한다. 모델이 고른 날과 원문에서 읽은 날이 다르면 None."""
    parsed = constraints.resolved_date.target_date if constraints.resolved_date else None
    offset = {"today": 0, "tomorrow": 1, "after_tomorrow": 2}.get(choice)
    if offset is None:
        if parsed is None:
            # "금요일"처럼 앞에서 말한 날짜를 이어받는다.
            dated = (resolve_korean_date(h.text, now) for h in reversed(talk.history))
            parsed = next((d.target_date for d in dated if d), None)
            if parsed and (parsed - now.date()).days in (0, 1, 2) and not talk.latest_said(r"요일|주말|\d\s*일"):
                return None
        return parsed.isoformat() if parsed and parsed >= now.date() else None
    day = now.date() + timedelta(days=offset)
    return day.isoformat() if parsed in (None, day) else None


def _clock(a: _Answers, now: datetime) -> str | None:
    hour, minute = a["hour"], a["minute"]
    if hour in (None, "unsaid") or minute in (None, "other"):
        return None
    # 자정 무렵은 어느 날의 운행인지 갈려서 넘긴다.
    return f"{hour[1:]}:{minute[1:]}" if int(hour[1:]) >= 4 else None


def _resolve_times(
    a: _Answers,
    constraints: Any,
    message: str,
    day: str,
    now: datetime,
    *,
    is_follow_up: bool = False,
    pick: str | None = None,
) -> dict[str, str] | None:
    """출발·도착 시각 조건. 시각이 없으면 빈 dict, 믿을 수 없으면 None."""
    clocks = len(list(CLOCK_PATTERN.finditer(message)))
    is_today = day == now.date().isoformat()
    effective_pick = pick or a["pick"]
    if constraints.offset_minutes is not None:
        # "30분 뒤"는 서버가 지금 시각에 더하는 쪽이 정확하다.
        if (
            clocks
            or not is_today
            or a["time_role"] == "arrive"
            or ("time_role" not in a._raw and "도착" in message)
            or constraints.after_time < format_hm(now)
        ):
            return None
        return {"afterTime": constraints.after_time}
    if is_follow_up and not clocks and effective_pick != "next":
        return {}  # 첫차·막차로 바꿔 물으면 앞에서 말한 시각은 필요 없다.
    if a["time_role"] in (None, "none"):
        if clocks or (effective_pick == "next" and _VAGUE_TIME.search(message)):
            return None
        # 앞에서 말한 시각을 이어받을지 항목끼리 다르게 읽었다.
        return None if is_follow_up and effective_pick == "next" and a["hour"] != "unsaid" else {}
    if not clocks and is_today and _RIGHT_NOW.search(message) and not _VAGUE_TIME.search(message):
        return {}
    clock = _clock(a, now)
    if clock is None or clocks > 1 or (is_today and clock <= format_hm(now)):
        return None
    return {{"depart": "afterTime", "before": "beforeTime", "arrive": "arriveBy"}[a["time_role"]]: clock}


# ---------------------------------------------------------------------------
# API 호출
# ---------------------------------------------------------------------------
def _key_setting(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _read_key() -> dict[str, Any]:
    """서비스 계정 키. 파일 경로가 있으면 파일을, 없으면 .env에 base64로 넣은 값을 읽는다."""
    path = _key_setting("AI_DECISION_CREDENTIALS_FILE")
    if path:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    return json.loads(base64.b64decode(_key_setting("AI_DECISION_CREDENTIALS_B64")))


class _Session:
    """서비스 계정 로그인을 프로세스에서 한 번만 하고, 토큰이 만료될 때만 새로 받는다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._credentials: Any = None
        self.paused_until = 0.0
        self.consecutive_failures = 0

    def record_success(self) -> None:
        self.consecutive_failures = 0

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
            self.paused_until = time.monotonic() + _PAUSE_SECONDS
            self.consecutive_failures = 0

    def token(self) -> tuple[str, str]:
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        with self._lock:
            if self._credentials is None:
                self._credentials = service_account.Credentials.from_service_account_info(_read_key(), scopes=[_SCOPE])
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            return self._credentials.token, self._credentials.project_id


_session = _Session()


def is_decision_enabled() -> bool:
    return bool(_key_setting("AI_DECISION_CREDENTIALS_FILE") or _key_setting("AI_DECISION_CREDENTIALS_B64"))


def _needs_time_questions(message: str, history: Sequence[AiHistoryMessage]) -> bool:
    """첫 질문에 시각 표현이 없으면 hour(25개 보기)·minute·time_role을 빼서 입력 토큰을 줄인다."""
    return bool(history) or bool(CLOCK_PATTERN.search(message)) or bool(_CLOCK_WORD_HINT.search(message))


def _build_request(message: str, now: datetime, history: Sequence[AiHistoryMessage]) -> dict[str, Any]:
    if not _needs_time_questions(message, history):
        questions = {key: value for key, value in _QUESTIONS.items() if key not in _TIME_KEYS}
        return {
            "model": DECISION_MODEL,
            "input": f"호서대 교통·생활 안내 챗봇에 들어온 질문: {message}",
            "questions": questions,
        }
    ambiguous = "오전·오후를 말하지 않았으면 학생의 일정으로 보아 자연스러운 쪽을 고른다."
    questions = {
        **_QUESTIONS,
        "hour": _choice(
            f"이용자가 말한 시각의 '시'는? {ambiguous} 지금은 {weekday_korean(now.weekday())}요일 {format_hm(now)}이다.",
            _HOURS,
        ),
    }
    if not history:
        return {
            "model": DECISION_MODEL,
            "input": f"호서대 교통·생활 안내 챗봇에 들어온 질문: {message}",
            "questions": questions,
        }
    for key in _INHERITED_KEYS:
        criteria = dict(questions[key]["criteria"])
        for unsaid in {"unsaid", "none"} & criteria.keys():
            criteria[unsaid] = "이번 질문과 이전 대화 어디에서도 말하지 않음"
        questions[key] = _choice(questions[key]["instructions"] + _INHERIT, criteria)
    lines = "\n".join(
        f"{'이용자' if h.role == 'user' else '챗봇'}: {' '.join(h.text.split())}" for h in history[-_HISTORY_MESSAGES:]
    )
    return {
        "model": DECISION_MODEL,
        "input": f"호서대 교통·생활 안내 챗봇의 대화\n이전 대화\n{lines}\n이번 질문\n이용자: {message}",
        "questions": {**questions, "link": _LINK_QUESTION},
    }


async def _ask(message: str, now: datetime, history: Sequence[AiHistoryMessage] = ()) -> dict[str, Any]:
    token, project = await asyncio.wait_for(asyncio.to_thread(_session.token), timeout=5)
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(
            _URL.format(project=project),
            headers={"Authorization": f"Bearer {token}"},
            json=_build_request(message, now, history),
        )
    response.raise_for_status()
    return response.json()


async def understand_question(
    *,
    message: str,
    campus: str,
    now: datetime,
    history: Sequence[AiHistoryMessage] = (),
    recent_context: str = "",
    allow_ask: bool = False,
    allow_local_lookup: bool = False,
    allow_taxi_lookup: bool = False,
) -> DecisionResult:
    """질문을 이해해 조회 조건으로 바꾼다. 실패해도 예외를 내지 않고 기존 Gemini에 맡긴다."""
    if not is_decision_enabled() or time.monotonic() < _session.paused_until:
        return DecisionResult()
    try:
        data = await _ask(message, now, history)
        tokens = int((data.get("usage") or {}).get("total_input_tokens") or 0)
        answers = data["answers"]
        _session.record_success()
    except Exception as exc:
        # 주소에 프로젝트 이름이 들어 있어 오류 내용은 남기지 않는다.
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else ""
        logger.warning("Decision 2 호출 실패, 기존 Gemini로 답합니다: %s %s", type(exc).__name__, status)
        _session.record_failure()
        return DecisionResult()
    try:
        routed = route_question(
            answers,
            message=message,
            campus=campus,
            now=now,
            history=history,
            recent_context=recent_context,
            allow_ask=allow_ask,
            allow_local_lookup=allow_local_lookup,
            allow_taxi_lookup=allow_taxi_lookup,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        logger.exception("Decision 2 답을 조회 조건으로 바꾸지 못했습니다")
        routed = None
    return DecisionResult(routed, tokens, answers)
