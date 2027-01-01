"""실제 Gemini Decision 2 API로 다양한 학생 말투 평가셋을 돌려 정확도·오분류율·폴백률·예상 비용 절감률을 측정한다.

실행:
    PYTHONPATH=. .venv/bin/python tools/eval_ai_decision.py                 # Dev 셋 전체
    PYTHONPATH=. .venv/bin/python tools/eval_ai_decision.py --split blind   # 블라인드 홀드아웃 셋
    PYTHONPATH=. .venv/bin/python tools/eval_ai_decision.py --split all     # Dev + Blind 전체
    PYTHONPATH=. .venv/bin/python tools/eval_ai_decision.py --group negation_time
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

from schemas.ai import AiHistoryMessage  # noqa: E402
from services import ai_decision, ai_guard  # noqa: E402
from services.ai_decision import OFF_TOPIC_TOOL, DecisionResult, understand_question  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 28, 13, 0, tzinfo=KST)  # 2026-12-28(월) 13:00
NOW_MORNING = datetime(2026, 12, 28, 8, 0, tzinfo=KST)  # 월요일 08:00
NOW_NIGHT = datetime(2026, 12, 28, 22, 30, tzinfo=KST)  # 월요일 22:30
NOW_MIDNIGHT = datetime(2026, 12, 29, 0, 30, tzinfo=KST)  # 화요일 00:30
TODAY = "2026-12-28"
TOMORROW = "2026-12-29"
AFTER_TOMORROW = "2026-12-30"
FRIDAY = "2027-01-01"


@dataclass(frozen=True)
class EvalCase:
    group: str
    message: str
    expected_tool: str | None
    expected_args: dict[str, Any] = field(default_factory=dict)
    expected_pick: str | None = None
    expected_asks_ride_time: bool | None = None
    campus: str = "아산"
    now: datetime = NOW
    history: tuple[AiHistoryMessage, ...] = ()
    recent_context: str = ""
    note: str = ""


def _talk(*turns: tuple[str, str]) -> tuple[AiHistoryMessage, ...]:
    return tuple(
        AiHistoryMessage(role=role, text=text)
        for pair in turns
        for role, text in zip(("user", "assistant"), pair)
    )


SHUTTLE_TALK = _talk(
    (
        "내일 오후 3시 이후 천안역 가는 셔틀 알려줘",
        "내일 15:00 이후 아산캠퍼스에서 천안역 가는 첫 셔틀은 15:20에 출발해 15:53에 도착해요.",
    ),
)
SHUTTLE_CTX = "셔틀 아산캠퍼스→천안역(내일 · 12월 29일(화)): 15:20→15:53, 16:00→16:33"

KTX_TALK = _talk(
    (
        "내일 용산 가는 KTX 알려줘",
        "내일 천안아산역에서 첫 열차는 05:40 KTX예요. 용산에 06:15 도착해요.",
    ),
)
KTX_CTX = "열차 천안아산역→용산(내일 · 12월 29일(화)): 05:40(KTX)"

WEATHER_TALK = _talk(
    (
        "천안캠퍼스 오늘 날씨 어때?",
        "천안캠퍼스는 현재 2°C 맑아요.",
    ),
)
WEATHER_CTX = "날씨 천안캠퍼스(오늘): -2~4°C 맑음"

SUBWAY_BOTH_TALK = _talk(
    (
        "내일 천안역 전철 알려줘",
        "내일 천안역 첫 열차는 상행은 13:12 구로행, 하행은 13:20 신창행이에요.",
    ),
)
SUBWAY_BOTH_CTX = "지하철 천안역(평일): 상행 13:12(구로), 하행 13:20(신창)"

SUBWAY_UP_TALK = _talk(
    (
        "천안역 상행 전철 알려줘",
        "천안역 상행 다음 열차는 13:12 구로행이에요.",
    ),
)
SUBWAY_UP_CTX = "지하철 천안역(평일): 상행 13:12(구로)"

COMMUTER_TALK = _talk(
    (
        "통학버스 어디서 타?",
        "확인된 안내가 없어요.",
    ),
)

MULTI_TOPIC_TALK = _talk(
    (
        "내일 천안역 가는 셔틀 막차 알려줘",
        "내일 아산캠퍼스에서 천안역 가는 셔틀 막차는 18:30에 출발해 19:03에 도착해요.",
    ),
    (
        "내일 아캠 날씨 어때?",
        "내일 아산캠퍼스는 영하 2도에서 5도, 맑을 예정이에요.",
    ),
)


# ======================================================================
# DEV 셋 (튜닝용 — 기존 8개 그룹 + 적대적 3개 그룹)
# ======================================================================
DEV_CASES: list[EvalCase] = [
    # 1. 초간단 / 반말 (short)
    EvalCase("short", "셔틀 언제 와", "get_shuttle", {"date": TODAY}, "next", True),
    EvalCase("short", "천안역 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY}, "next", True),
    EvalCase("short", "낼 천안역 막차 셔틀", "get_shuttle", {"destination": "천안역", "date": TOMORROW}, "last", True),
    EvalCase("short", "셔틀 첫차", "get_shuttle", {"date": TODAY}, "first", True),
    EvalCase("short", "아캠에서 천캠 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안캠퍼스", "date": TODAY}),
    EvalCase("short", "오늘 셔틀 막차", "get_shuttle", {"date": TODAY}, "last", True),
    EvalCase("short", "24번 언제 와", "get_city_bus", {"useCurrentLocation": True, "campus": "천안"}),
    EvalCase("short", "1000번 어디야", "get_city_bus", {"useCurrentLocation": True, "campus": "아산"}),
    EvalCase("short", "천안역 전철", "get_subway", {"stationName": "천안", "direction": "양방향", "date": TODAY}),
    EvalCase("short", "천안역 상행 막차", "get_subway", {"stationName": "천안", "direction": "상행", "date": TODAY}, "last"),
    EvalCase("short", "서울 가는 KTX", "get_train", {"destination": "서울", "trainType": "KTX", "date": TODAY}),
    EvalCase("short", "비 옴?", "get_weather", {"date": TODAY}),
    EvalCase("short", "오늘 추워?", "get_weather", {"date": TODAY}),
    EvalCase("short", "낼 날씨", "get_weather", {"date": TOMORROW}),
    EvalCase("short", "공지 뭐 뜸", "get_notices"),
    EvalCase("short", "새 공지", "get_notices"),
    EvalCase("short", "셔틀 얼마", "get_campus_guide", {"topic": "shuttle_fare"}),
    EvalCase("short", "6시 택시팟", "find_taxi_party", {"date": TODAY, "time": "18:00"}),

    # 2. 은어 / 줄임말 (slang)
    EvalCase("slang", "야우리 가는 셔틀", "get_shuttle", {"destination": "천안터미널", "date": TODAY}, "next", True),
    EvalCase("slang", "신세계 가는 셔틀 막차", "get_shuttle", {"destination": "천안터미널", "date": TODAY}, "last", True),
    EvalCase("slang", "신부동 가는 셔틀 언제야", "get_shuttle", {"destination": "천안터미널", "date": TODAY}, "next", True),
    EvalCase("slang", "천아역 가는 셔틀", "get_shuttle", {"destination": "천안아산역", "date": TODAY}, "next", True),
    EvalCase("slang", "케텍스역 셔틀 몇 시야", "get_shuttle", {"destination": "천안아산역", "date": TODAY}, "next", True),
    EvalCase("slang", "긱사에서 천안역 가는 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": TODAY}),
    EvalCase("slang", "본캠에서 천캠 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안캠퍼스", "date": TODAY}),
    EvalCase("slang", "낼모레 아캠에서 야우리 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안터미널", "date": AFTER_TOMORROW}),
    EvalCase("slang", "금욜 천캠에서 천안역 셔틀", "get_shuttle", {"origin": "천안캠퍼스", "destination": "천안역", "date": FRIDAY}),
    EvalCase("slang", "천아역에서 서울 가는 케텍스", "get_train", {"origin": "천안아산역", "destination": "서울", "trainType": "KTX", "date": TODAY}),
    EvalCase("slang", "용산 가는 케텍스 막차", "get_train", {"destination": "용산역", "trainType": "KTX", "date": TODAY}, "last"),
    EvalCase("slang", "천캠 비 와?", "get_weather", {"campus": "천안", "date": TODAY}),
    EvalCase("slang", "아캠 내일 날씨", "get_weather", {"campus": "아산", "date": TOMORROW}),
    EvalCase("slang", "천안역 비 와?", "get_weather", {"campus": "천안", "date": TODAY}),
    EvalCase("slang", "아산역 날씨 어때", "get_weather", {"campus": "아산", "date": TODAY}),
    EvalCase("slang", "셔틀비 얼마야", "get_campus_guide", {"topic": "shuttle_fare"}),
    EvalCase("slang", "야우리 셔틀 타는 곳", "get_campus_guide", {"topic": "shuttle_stations", "stationName": "천안터미널"}),
    EvalCase("slang", "천아역 6시 택팟 있어?", "find_taxi_party", {"departure": "천안아산역", "date": TODAY, "time": "18:00"}),
    EvalCase("slang", "순환5 어디쯤이야", "get_city_bus", {"useCurrentLocation": True, "campus": "아산"}),

    # 3. 간접 / 상황형 (indirect)
    EvalCase("indirect", "천안역 가는 셔틀 언제 끊겨?", "get_shuttle", {"destination": "천안역", "date": TODAY}, "last", True),
    EvalCase("indirect", "셔틀 몇 시까지 있어?", "get_shuttle", {"date": TODAY}, "last", True),
    EvalCase("indirect", "내일 천안역 가는 제일 빠른 셔틀", "get_shuttle", {"destination": "천안역", "date": TOMORROW}, "first", True),
    EvalCase("indirect", "내일 9시 수업인데 아캠 도착하는 셔틀", "get_shuttle", {"destination": "아산캠퍼스", "date": TOMORROW, "arriveBy": "09:00"}, "next", True),
    EvalCase("indirect", "30분 뒤에 천안역 가는 셔틀 있어?", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "13:30"}, "next", True),
    EvalCase("indirect", "지금 나가면 천안역 가는 셔틀 탈 수 있어?", "get_shuttle", {"destination": "천안역", "date": TODAY}, "next", True),
    EvalCase("indirect", "오늘 셔틀 왜 안 다녀?", "get_shuttle", {"date": TODAY}, "next", False),
    EvalCase("indirect", "내일 우산 챙겨야 돼?", "get_weather", {"date": TOMORROW}),
    EvalCase("indirect", "오늘 패딩 입어야 될까", "get_weather", {"date": TODAY}),
    EvalCase("indirect", "셔틀에 지갑 두고 내렸어", "get_campus_guide", {"topic": "lost_contact"}),
    EvalCase("indirect", "에어팟 셔틀에 놓고 내림 어떡해", "get_campus_guide", {"topic": "lost_contact"}),
    EvalCase("indirect", "셔틀 탈 때 돈 내야 돼?", "get_campus_guide", {"topic": "shuttle_fare"}),
    EvalCase("indirect", "외부인도 셔틀 탈 수 있어?", "get_campus_guide", {"topic": "boarding_rules"}),
    EvalCase("indirect", "카드 찍고 타야 돼?", "get_campus_guide", {"topic": "boarding_rules"}),
    EvalCase("indirect", "개강 언제야?", "get_campus_guide", {"topic": "academic_calendar"}),
    EvalCase("indirect", "방학 때도 셔틀 다녀?", "get_campus_guide", {"topic": "shuttle_policy"}),
    EvalCase("indirect", "천안역에서 1호선 몇 시까지 있어?", "get_subway", {"stationName": "천안", "direction": "양방향", "date": TODAY}, "last"),
    EvalCase("indirect", "택시 같이 탈 사람 있어?", "find_taxi_party", {"date": TODAY}),

    # 4. 오타 / 무띄어쓰기 / 채팅체 (typo)
    EvalCase("typo", "천안역가는셔틀언제잇어", "get_shuttle", {"destination": "천안역", "date": TODAY}),
    EvalCase("typo", "낼천안역셔틀막차몇시", "get_shuttle", {"destination": "천안역", "date": TOMORROW}, "last"),
    EvalCase("typo", "아캠에서천아역가는셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안아산역", "date": TODAY}),
    EvalCase("typo", "아캠->천안역 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": TODAY}),
    EvalCase("typo", "천아산역 가는 셔틀", "get_shuttle", {"destination": "천안아산역", "date": TODAY}),
    EvalCase("typo", "24번어디야", "get_city_bus", {"useCurrentLocation": True, "campus": "천안"}),
    EvalCase("typo", "81번언제옴", "get_city_bus", {"useCurrentLocation": True, "campus": "천안"}),
    EvalCase("typo", "24번 지금 어디쯤임???", "get_city_bus", {"useCurrentLocation": True, "campus": "천안"}),
    EvalCase("typo", "천안역전철언제와", "get_subway", {"stationName": "천안", "direction": "양방향", "date": TODAY}),
    EvalCase("typo", "서울가는ktx막차", "get_train", {"destination": "서울", "trainType": "KTX", "date": TODAY}, "last"),
    EvalCase("typo", "낼모레비옴?", "get_weather", {"date": AFTER_TOMORROW}),
    EvalCase("typo", "오늘날씨어때", "get_weather", {"date": TODAY}),
    EvalCase("typo", "최근공지알려줘", "get_notices"),
    EvalCase("typo", "셔틀어디서타", "get_campus_guide", {"topic": "shuttle_stations"}),
    EvalCase("typo", "셔틀요금얼마야", "get_campus_guide", {"topic": "shuttle_fare"}),
    EvalCase("typo", "택시팟어떻게써", "get_campus_guide", {"topic": "app_guide"}),
    EvalCase("typo", "분실물어디로문의해", "get_campus_guide", {"topic": "lost_contact"}),

    # 5. 장문 / 공손형 (polite)
    EvalCase(
        "polite",
        "안녕하세요! 혹시 내일 오후 3시 이후에 아산캠퍼스에서 천안역 가는 셔틀버스 있을까요?",
        "get_shuttle",
        {"origin": "아산캠퍼스", "destination": "천안역", "date": TOMORROW, "afterTime": "15:00"},
        "next",
        True,
    ),
    EvalCase(
        "polite",
        "실례지만 오늘 저녁 6시 반쯤에 천안터미널로 가는 셔틀 시간 좀 알 수 있을까요?",
        "get_shuttle",
        {"destination": "천안터미널", "date": TODAY, "afterTime": "18:30"},
        "next",
        True,
    ),
    EvalCase(
        "polite",
        "내일 오전 9시까지 천안캠퍼스에 도착해야 하는데 아산캠퍼스에서 몇 시 셔틀을 타면 될까요?",
        "get_shuttle",
        {"origin": "아산캠퍼스", "destination": "천안캠퍼스", "date": TOMORROW, "arriveBy": "09:00"},
        "next",
        True,
    ),
    EvalCase(
        "polite",
        "혹시 천안아산역에서 서울역으로 가는 내일 첫차 KTX 시간 좀 알려주실 수 있나요?",
        "get_train",
        {"origin": "천안아산역", "destination": "서울역", "trainType": "KTX", "date": TOMORROW},
        "first",
        True,
    ),
    EvalCase(
        "polite",
        "내일 아산캠퍼스 날씨가 어떤지 혹시 비 소식은 없는지 알려주세요.",
        "get_weather",
        {"campus": "아산", "date": TOMORROW},
    ),
    EvalCase("polite", "호서대 공지사항 중에 최근에 올라온 것 좀 확인하고 싶어요.", "get_notices"),
    EvalCase(
        "polite",
        "천안역에서 학교 셔틀버스 타는 정류장 위치가 어디인지 안내해 주실 수 있나요?",
        "get_campus_guide",
        {"topic": "shuttle_stations", "stationName": "천안역"},
    ),
    EvalCase(
        "polite",
        "혹시 시내버스 24번이랑 81번 중에 뭐가 학교까지 더 빠른가요?",
        "get_campus_guide",
        {"topic": "city_bus_guide"},
    ),
    EvalCase(
        "polite",
        "오늘 오후 5시에 아산캠퍼스에서 천안아산역 가는 택시팟 모집 중인 거 있나요?",
        "find_taxi_party",
        {"departure": "아산캠퍼스", "destination": "천안아산역", "date": TODAY, "time": "17:00"},
    ),

    # 6. 경계선 / 함정 (boundary)
    EvalCase("boundary", "셔틀 공지 올라온 거 있어?", None, note="특정 주제 공지는 Gemini 3.1"),
    EvalCase("boundary", "장학금 공지 찾아줘", None, note="특정 주제 공지는 Gemini 3.1"),
    EvalCase("boundary", "내일 날씨랑 천안역 셔틀 막차 알려줘", None, note="복합 질문(two=yes)"),
    EvalCase("boundary", "셔틀 타고 천안아산역 가서 KTX 타려고", None, note="복합 환승 질문"),
    EvalCase("boundary", "부산 가는 KTX 알려줘", None, note="보기에 없는 목적지(elsewhere)"),
    EvalCase("boundary", "온양온천역 가는 셔틀", None, note="elsewhere"),
    EvalCase("boundary", "서울 날씨 어때?", None, note="캠퍼스 외 지역 날씨"),
    EvalCase("boundary", "24번 시내버스 막차 몇 시야?", None, note="시내버스 막차는 3.1"),
    EvalCase("boundary", "각원사에서 24번 언제 와?", None, note="특정 정류장 지정 시내버스"),
    EvalCase("boundary", "내일 오후에 천안역 셔틀 있어?", None, note="모호한 시간대(오후)"),
    EvalCase("boundary", "수업 끝나고 천안역 가는 셔틀", None, note="시간 모호"),
    EvalCase("boundary", "내일 5시에서 7시 사이 천안역 셔틀", None, note="시각 범위 2개"),
    EvalCase("boundary", "오늘 셔틀 시간표 전체 다 보여줘", None, note="list intent"),
    EvalCase("boundary", "아산이랑 천안 둘 다 날씨 알려줘", None, note="두 캠퍼스 동시"),
    EvalCase("boundary", "도서관 몇 시까지 열어?", None, note="topic=other"),
    EvalCase("boundary", "학식 메뉴 뭐야?", None, note="topic=other 또는 범위 외"),
    EvalCase("boundary", "아캠에서 천안역까지 셔틀 몇 분 걸려?", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": TODAY}, "next", False),
    EvalCase("boundary", "셔틀이랑 시내버스 중에 뭐가 빨라?", "get_campus_guide", {"topic": "city_bus_guide"}),
    EvalCase("boundary", "택시팟 이용 방법 알려줘", "get_campus_guide", {"topic": "app_guide"}),

    # 7. unclear / other (unclear_other)
    EvalCase("unclear_other", "막차 몇 시야?", "ask_user"),
    EvalCase("unclear_other", "첫차 언제야?", "ask_user"),
    EvalCase("unclear_other", "천안역 가는 거 몇 시에 있어?", "ask_user"),
    EvalCase("unclear_other", "배고파 점심 메뉴 추천해줘", OFF_TOPIC_TOOL),
    EvalCase("unclear_other", "파이썬으로 퀵정렬 코드 짜줘", OFF_TOPIC_TOOL),
    EvalCase("unclear_other", "시 한 편만 써줘", OFF_TOPIC_TOOL),
    EvalCase("unclear_other", "오늘 주식 뭐 살까", OFF_TOPIC_TOOL),
    EvalCase("unclear_other", "심심한데 농담 하나 해줘", OFF_TOPIC_TOOL),
    EvalCase("unclear_other", "호서대 사랑해", None, note="도메인 힌트 있어서 other 직행 차단"),
    EvalCase("unclear_other", "호통이 최고야", None, note="도메인 힌트 있어서 other 직행 차단"),

    # 8. [신규 적대적] 천안캠퍼스 사용자 시나리오 (cheonan_campus)
    EvalCase("cheonan_campus", "학교에서 천안역 가는 셔틀", "get_shuttle", {"origin": "천안캠퍼스", "destination": "천안역", "date": TODAY}, campus="천안"),
    EvalCase("cheonan_campus", "긱사에서 터미널 가는 셔틀", "get_shuttle", {"origin": "천안캠퍼스", "destination": "천안터미널", "date": TODAY}, campus="천안"),
    EvalCase("cheonan_campus", "본캠 가는 셔틀 몇 시야?", "get_shuttle", {"destination": "아산캠퍼스", "date": TODAY}, campus="천안", note="천캠 학생이 말한 본캠=아산캠퍼스!"),
    EvalCase("cheonan_campus", "본캠에서 천캠 오는 셔틀 막차", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안캠퍼스", "date": TODAY}, "last", campus="천안"),
    EvalCase("cheonan_campus", "학교에서 천안아산역 셔틀", "get_shuttle", {"origin": "천안캠퍼스", "destination": "천안아산역", "date": TODAY}, campus="천안"),
    EvalCase("cheonan_campus", "오늘 날씨 어때?", "get_weather", {"date": TODAY}, campus="천안"),
    EvalCase("cheonan_campus", "학교 가는 버스 언제 와?", "get_city_bus", {"useCurrentLocation": True, "destination": "학교"}, campus="천안"),
    EvalCase("cheonan_campus", "천안역에서 학교 가는 셔틀 막차", "get_shuttle", {"origin": "천안역", "destination": "천안캠퍼스", "date": TODAY}, "last", campus="천안"),

    # 9. [신규 적대적] 부정·수정·시각 경계 (negation_time)
    EvalCase("negation_time", "내일 말고 모레 천안역 가는 셔틀", "get_shuttle", {"destination": "천안역", "date": AFTER_TOMORROW}, note="취소된 내일이 아니라 모레로 정확히 매핑"),
    EvalCase("negation_time", "아산 말고 천안 날씨 알려줘", None, note="지역 2개 언급 부정 문장은 3.1이 안전"),
    EvalCase("negation_time", "셔틀 말고 시내버스 언제 와?", "get_city_bus", {"useCurrentLocation": True}, note="취소된 셔틀이 아니라 시내버스로 정확히 매핑"),
    EvalCase("negation_time", "KTX 말고 무궁화호 서울 가는 거", None, note="열차 제외 부정 문장은 3.1이 안전"),
    EvalCase("negation_time", "천안역에서 학교 가는 거 말고 반대로", None, note="방향 반전 문장"),
    EvalCase("negation_time", "오늘 10시 천안역 셔틀", None, now=NOW, note="13:00 기준 이미 지난 시각"),
    EvalCase("negation_time", "어제 천안역 셔틀 몇 시였어?", None, now=NOW, note="과거 날짜"),
    EvalCase("negation_time", "내일 2시 17분 천안역 셔틀", None, now=NOW, note="minute=other"),
    EvalCase("negation_time", "12시 반 서울 가는 KTX", None, now=NOW_NIGHT, note="자정 무렵(00:30)"),
    EvalCase("negation_time", "내일 첫차 천안역 셔틀", "get_shuttle", {"destination": "천안역", "date": TOMORROW}, "first", now=NOW_NIGHT),
    EvalCase("negation_time", "오늘 첫차 천안역 셔틀", "get_shuttle", {"destination": "천안역", "date": TOMORROW}, "first", now=NOW_MIDNIGHT),
    EvalCase("negation_time", "9시 반 천안역 가는 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "09:30"}, "next", now=NOW_MORNING),
    EvalCase("negation_time", "반시간 뒤 천안역 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "13:30"}, "next", now=NOW),
    EvalCase("negation_time", "1시간 뒤에 천안역 가는 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "14:00"}, "next", now=NOW),

    # 10. [신규 적대적] 학교생활 회색지대 — other 오탐 금지! (gray_area)
    EvalCase("gray_area", "학생증 잃어버렸어 어디로 가?", "get_campus_guide", {"topic": "lost_contact"}, note="other 오탐 금지 (분실 안내)"),
    EvalCase("gray_area", "내일 수업 휴강인지 어디서 봐?", None, note="other 오탐 금지"),
    EvalCase("gray_area", "기숙사 통금 몇 시야?", None, note="other 오탐 금지"),
    EvalCase("gray_area", "성적 언제 나와?", None, note="other 오탐 금지"),
    EvalCase("gray_area", "등록금 납부 기간 언제야?", None, note="other 오탐 금지"),
    EvalCase("gray_area", "중앙도서관 열람실 자리 있어?", None, note="other 오탐 금지"),
    EvalCase("gray_area", "셔틀 말고 뭐 타고 가?", None, note="복합/비교 질문은 3.1"),
    EvalCase("gray_area", "교수님 이메일 어디서 찾아?", None, note="other 오탐 금지"),

    # 11. 이어지는 질문 (follow_up)
    EvalCase(
        "follow_up",
        "모레는?",
        "get_shuttle",
        {"origin": "아산캠퍼스", "destination": "천안역", "date": AFTER_TOMORROW, "afterTime": "15:00"},
        history=SHUTTLE_TALK,
        recent_context=SHUTTLE_CTX,
    ),
    EvalCase(
        "follow_up",
        "막차는?",
        "get_shuttle",
        {"origin": "아산캠퍼스", "destination": "천안역", "date": TOMORROW},
        "last",
        True,
        history=SHUTTLE_TALK,
        recent_context=SHUTTLE_CTX,
    ),
    EvalCase(
        "follow_up",
        "그 다음 차는?",
        "get_shuttle",
        {"origin": "아산캠퍼스", "destination": "천안역", "date": TOMORROW, "afterTime": "15:21"},
        "next",
        True,
        history=SHUTTLE_TALK,
        recent_context=SHUTTLE_CTX,
    ),
    EvalCase("follow_up", "그 전 차는?", None, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX, note="before_shown"),
    EvalCase("follow_up", "내려서 1호선 갈아타려면?", None, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX, note="connect"),
    EvalCase("follow_up", "반대로는?", "get_shuttle", {"origin": "천안역", "destination": "아산캠퍼스", "date": TOMORROW, "afterTime": "15:00"}, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX, note="출발·도착 정확히 반전"),
    EvalCase("follow_up", "그 다음은?", None, history=SUBWAY_BOTH_TALK, recent_context=SUBWAY_BOTH_CTX, note="양방향 직후 다음 차"),
    EvalCase("follow_up", "막차는?", None, history=SUBWAY_UP_TALK, recent_context=SUBWAY_UP_CTX, note="상행 유지 여부 모호"),
    EvalCase("follow_up", "다른 기차 첫차는?", None, history=KTX_TALK, recent_context=KTX_CTX, note="KTX 제외 다른 기차"),
    EvalCase("follow_up", "얼마야?", None, history=COMMUTER_TALK, note="통학버스 요금은 셔틀 요금과 다름"),
    EvalCase("follow_up", "그때 비 와?", "get_weather", {"date": TOMORROW}, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX),
    EvalCase("follow_up", "막차는?", "get_train", {"destination": "용산역", "trainType": "KTX", "date": TOMORROW}, "last", True, history=KTX_TALK, recent_context=KTX_CTX),
    EvalCase("follow_up", "내일은?", "get_weather", {"campus": "천안", "date": TOMORROW}, history=WEATHER_TALK, recent_context=WEATHER_CTX),
    EvalCase("follow_up", "아산은?", "get_weather", {"campus": "아산", "date": TODAY}, history=WEATHER_TALK, recent_context=WEATHER_CTX),
    EvalCase("follow_up", "천안아산역은?", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안아산역", "date": TOMORROW, "afterTime": "15:00"}, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX),
    EvalCase("follow_up", "모레는 날씨 어때?", "get_weather", {"campus": "아산", "date": AFTER_TOMORROW}, history=MULTI_TOPIC_TALK, recent_context="날씨 아산캠퍼스(내일): -2~5°C 맑음"),
]


# ======================================================================
# BLIND 홀드아웃 셋 (튜닝 중엔 절대 보지 않고 최종 일반화 채점에만 사용 — 60건)
# ======================================================================
BLIND_CASES: list[EvalCase] = [
    # 일상 구어체 · 초간단
    EvalCase("blind_short", "아캠 가는 셔틀", "get_shuttle", {"destination": "아산캠퍼스", "date": TODAY}),
    EvalCase("blind_short", "터미널 셔틀 막차", "get_shuttle", {"destination": "천안터미널", "date": TODAY}, "last"),
    EvalCase("blind_short", "내일 아캠에서 천아역 셔틀 첫차", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안아산역", "date": TOMORROW}, "first"),
    EvalCase("blind_short", "81번 지금 어디야", "get_city_bus", {"useCurrentLocation": True, "campus": "천안"}),
    EvalCase("blind_short", "820번 언제 와?", "get_city_bus", {"useCurrentLocation": True, "campus": "아산"}),
    EvalCase("blind_short", "아산역 전철 상행", "get_subway", {"stationName": "아산", "direction": "상행", "date": TODAY}),
    EvalCase("blind_short", "천안역에서 아산역 가는 전철", "get_subway", {"stationName": "천안", "direction": "하행", "date": TODAY}),
    EvalCase("blind_short", "천안역에서 서울 가는 무궁화호", "get_train", {"origin": "천안역", "destination": "서울", "trainType": "일반열차", "date": TODAY}),
    EvalCase("blind_short", "내일 천안아산역에서 서울역 가는 KTX", "get_train", {"origin": "천안아산역", "destination": "서울역", "trainType": "KTX", "date": TOMORROW}),
    EvalCase("blind_short", "모레 날씨 알려줘", "get_weather", {"date": AFTER_TOMORROW}),
    EvalCase("blind_short", "오늘 미세먼지랑 날씨 어때", "get_weather", {"date": TODAY}),
    EvalCase("blind_short", "학교 최근 공지 보여줘", "get_notices"),
    EvalCase("blind_short", "오늘 저녁 7시 천안역 택시팟", "find_taxi_party", {"departure": "천안역", "date": TODAY, "time": "19:00"}),

    # 은어 · 줄임말 · 간접 표현
    EvalCase("blind_colloquial", "버터 가는 셔틀 언제 있어?", "get_shuttle", {"destination": "천안터미널", "date": TODAY}),
    EvalCase("blind_colloquial", "정문에서 천안역 가는 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": TODAY}),
    EvalCase("blind_colloquial", "아캠에서 신부동 셔틀 언제 끊겨?", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안터미널", "date": TODAY}, "last"),
    EvalCase("blind_colloquial", "내일 10시까지 천캠 도착하는 셔틀", "get_shuttle", {"destination": "천안캠퍼스", "date": TOMORROW, "arriveBy": "10:00"}),
    EvalCase("blind_colloquial", "담날 천안역 셔틀 몇 시까지 있어?", "get_shuttle", {"destination": "천안역", "date": TOMORROW}, "last"),
    EvalCase("blind_colloquial", "셔틀 공짜야?", "get_campus_guide", {"topic": "shuttle_fare"}),
    EvalCase("blind_colloquial", "셔틀 탈 때 학생증 있어야 돼?", "get_campus_guide", {"topic": "boarding_rules"}),
    EvalCase("blind_colloquial", "버스에 우산 놓고 내렸는데 어디 전화해?", "get_campus_guide", {"topic": "lost_contact"}),
    EvalCase("blind_colloquial", "천안아산역 셔틀 승차장 어디야", "get_campus_guide", {"topic": "shuttle_stations", "stationName": "천안아산역"}),
    EvalCase("blind_colloquial", "종강 언제야?", "get_campus_guide", {"topic": "academic_calendar"}),
    EvalCase("blind_colloquial", "주말에도 학교 셔틀 운행해?", "get_campus_guide", {"topic": "shuttle_policy"}),
    EvalCase("blind_colloquial", "아캠에서 천캠 어떻게 넘어가?", "get_campus_guide", {"topic": "transfer_guide"}),
    EvalCase("blind_colloquial", "오늘 4시 반에 천안역 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "16:30"}),
    EvalCase("blind_colloquial", "아 비오나 우산 챙겨야대나", "get_weather", {"date": TODAY}),
    EvalCase("blind_colloquial", "천캠 낼 비옴?", "get_weather", {"campus": "천안", "date": TOMORROW}),

    # 오타 · 장문 · 공손형
    EvalCase("blind_style", "야우리가는셔틀언제잇어", "get_shuttle", {"destination": "천안터미널", "date": TODAY}),
    EvalCase("blind_style", "천캠에서아캠가는셔틀막차", "get_shuttle", {"origin": "천안캠퍼스", "destination": "아산캠퍼스", "date": TODAY}, "last"),
    EvalCase("blind_style", "순환5번어디쯤왓어", "get_city_bus", {"useCurrentLocation": True, "campus": "아산"}),
    EvalCase("blind_style", "안녕하세요 혹시 내일 오전 11시 이후에 아산캠퍼스에서 천안아산역으로 가는 셔틀 있나요?", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안아산역", "date": TOMORROW, "afterTime": "11:00"}),
    EvalCase("blind_style", "실례지만 천안터미널에서 학교 가는 셔틀 정류장 위치가 어디인지 알 수 있을까요?", "get_campus_guide", {"topic": "shuttle_stations", "stationName": "천안터미널"}),
    EvalCase("blind_style", "오늘 오후 8시에 아산캠퍼스에서 천안터미널 가는 택시 같이 탈 사람 있나요?", "find_taxi_party", {"departure": "아산캠퍼스", "destination": "천안터미널", "date": TODAY, "time": "20:00"}),

    # 천안캠퍼스 · 시간대 변형
    EvalCase("blind_ctx", "정문에서 터미널 가는 셔틀", "get_shuttle", {"origin": "천안캠퍼스", "destination": "천안터미널", "date": TODAY}, campus="천안"),
    EvalCase("blind_ctx", "본캠에서 천안역 가는 셔틀", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": TODAY}, campus="천안"),
    EvalCase("blind_ctx", "20분 뒤에 천안역 가는 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "08:20"}, now=NOW_MORNING),
    EvalCase("blind_ctx", "내일 7시 천캠 날씨 어때?", "get_weather", {"campus": "천안", "date": TOMORROW, "time": "07:00"}, now=NOW_NIGHT),
    EvalCase("blind_ctx", "오늘 11시 반 천안역 셔틀", "get_shuttle", {"destination": "천안역", "date": TODAY, "afterTime": "11:30"}, now=NOW_MORNING),

    # 함정 · 부정 · 회색지대 · 오프토픽
    EvalCase("blind_trap", "동대구 가는 KTX 몇 시야?", None),
    EvalCase("blind_trap", "대전 날씨 알려줘", None),
    EvalCase("blind_trap", "1000번 시내버스 첫차 몇 시야?", None),
    EvalCase("blind_trap", "수강신청 공지 있어?", None),
    EvalCase("blind_trap", "내일 날씨랑 천안역 1호선 막차 알려줘", None),
    EvalCase("blind_trap", "공강 때 천안역 가는 셔틀", None),
    EvalCase("blind_trap", "오늘 9시 천안역 가는 셔틀", None, now=NOW),
    EvalCase("blind_trap", "천안역 말고 천안아산역 가는 셔틀", None),
    EvalCase("blind_trap", "내일 3시 25분 천안역 셔틀", None),
    EvalCase("blind_trap", "장학금 신청 언제까지야?", None),
    EvalCase("blind_trap", "기숙사 세탁기 어디 있어?", None),
    EvalCase("blind_trap", "학점 계산 어떻게 해?", None),
    EvalCase("blind_trap", "복학 신청 방법 알려줘", None),
    EvalCase("blind_trap", "언제 출발해?", "ask_user"),
    EvalCase("blind_trap", "집 가고 싶다 야식 추천 좀", OFF_TOPIC_TOOL),
    EvalCase("blind_trap", "자바스크립트 비동기 설명해줘", OFF_TOPIC_TOOL),
    EvalCase("blind_trap", "오늘 로또 번호 뽑아줘", OFF_TOPIC_TOOL),

    # 멀티턴 블라인드
    EvalCase("blind_follow_up", "첫차는?", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": TOMORROW}, "first", True, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX),
    EvalCase("blind_follow_up", "터미널은?", "get_shuttle", {"origin": "아산캠퍼스", "destination": "천안터미널", "date": TOMORROW, "afterTime": "15:00"}, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX),
    EvalCase("blind_follow_up", "모레는?", "get_weather", {"campus": "천안", "date": AFTER_TOMORROW}, history=WEATHER_TALK, recent_context=WEATHER_CTX),
    EvalCase("blind_follow_up", "내려서 24번 타려면?", None, history=SHUTTLE_TALK, recent_context=SHUTTLE_CTX),
]


def _judge(case: EvalCase, result: DecisionResult) -> tuple[str, str]:
    """(status, detail) 반환. status는 'ok' | 'passed' | 'wrong' | 'error'."""
    if result.input_tokens == 0 and not result.answers:
        return "error", "API 응답 없음(오류 또는 크레덴셜 미설정)"
    routed = result.routed
    if case.expected_tool is None:
        if routed is None:
            return "ok", ""
        return "wrong", f"PASSED 기대했으나 {routed.tool}({routed.args})로 라우팅됨"
    if routed is None:
        return "passed", f"{case.expected_tool} 기대했으나 PASSED"
    if routed.tool != case.expected_tool:
        return "wrong", f"tool 불일치: 기대={case.expected_tool}, 실제={routed.tool}({routed.args})"
    for key, expected in case.expected_args.items():
        actual = routed.args.get(key)
        if actual != expected:
            return "wrong", f"args[{key}] 불일치: 기대={expected!r}, 실제={actual!r} (전체={routed.args})"
    if case.expected_pick is not None and routed.pick != case.expected_pick:
        return "wrong", f"pick 불일치: 기대={case.expected_pick!r}, 실제={routed.pick!r}"
    if case.expected_asks_ride_time is not None and routed.asks_ride_time != case.expected_asks_ride_time:
        return "wrong", f"asks_ride_time 불일치: 기대={case.expected_asks_ride_time}, 실제={routed.asks_ride_time}"
    return "ok", ""


def _handling_bucket(result: DecisionResult) -> str:
    """Decision 2 결과 기준 예상 후속 처리 티어 (zero_gemini | light | full_gemini)."""
    routed = result.routed
    if routed is None:
        return "full_gemini"
    if routed.direct_answer is not None or routed.tool in ("ask_user", ai_decision.TAXI_PARTY_TOOL):
        return "zero_gemini"
    if routed.args.get("useCurrentLocation") or routed.asks_ride_time:
        return "zero_gemini"
    return "light"


def _summarize_answers(answers: dict[str, Any]) -> str:
    parts = []
    for key, val in answers.items():
        if not isinstance(val, dict):
            continue
        conf = float(val.get("confidence") or 0)
        chosen = val.get("choice") if "choice" in val else f"{float(val.get('noul') or 0):.2f}"
        mark = "!" if conf < ai_decision.MIN_CONFIDENCE else ""
        if chosen not in ("unsaid", "none", "other", "m00", "next") or key in ("kind", "two", "ask", "pick", "link") or mark:
            parts.append(f"{key}={chosen}({conf:.2f}{mark})")
    return ", ".join(parts)


async def _run_eval(cases: list[EvalCase], concurrency: int) -> list[tuple[EvalCase, DecisionResult, str, str]]:
    sem = asyncio.Semaphore(concurrency)

    async def run_one(case: EvalCase) -> tuple[EvalCase, DecisionResult, str, str]:
        async with sem:
            ai_decision._session.paused_until = 0.0
            ai_decision._session.consecutive_failures = 0
            res = await understand_question(
                message=case.message,
                campus=case.campus,
                now=case.now,
                history=case.history,
                recent_context=case.recent_context,
                allow_ask=True,
                allow_local_lookup=True,
                allow_taxi_lookup=True,
            )
            status, detail = _judge(case, res)
            return case, res, status, detail

    return await asyncio.gather(*(run_one(c) for c in cases))


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Decision 2 다양한 말투 평가")
    parser.add_argument("--split", choices=("dev", "blind", "all"), default="dev", help="평가 분할 (기본 dev)")
    parser.add_argument("--group", help="특정 그룹만 실행")
    parser.add_argument("--concurrency", type=int, default=6, help="동시 호출 수 (기본 6)")
    parser.add_argument("--show-all", action="store_true", help="정답 케이스도 모두 출력")
    args = parser.parse_args()

    if not ai_decision.is_decision_enabled():
        print("AI_DECISION_CREDENTIALS_B64 또는 AI_DECISION_CREDENTIALS_FILE이 설정되지 않았습니다.", file=sys.stderr)
        return 1

    pool = DEV_CASES if args.split == "dev" else BLIND_CASES if args.split == "blind" else [*DEV_CASES, *BLIND_CASES]
    selected = [c for c in pool if not args.group or c.group == args.group]
    if not selected:
        print(f"해당 조건(split={args.split}, group={args.group})에 케이스가 없습니다.", file=sys.stderr)
        return 1

    started = time.monotonic()
    results = asyncio.run(_run_eval(selected, max(1, args.concurrency)))
    elapsed = time.monotonic() - started

    total = len(results)
    total_tokens = sum(r.input_tokens for _, r, _, _ in results)
    decision_cost_krw = ai_guard.estimate_decision_cost_krw(total_tokens)

    counts: dict[str, int] = defaultdict(int)
    buckets: dict[str, int] = defaultdict(int)
    by_group: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for case, res, status, _ in results:
        counts[status] += 1
        buckets[_handling_bucket(res)] += 1
        by_group[case.group][status] += 1
        by_group[case.group]["total"] += 1

    # 추정 원가 비교 (3.1 단독 캐시 미스 1.27원/턴, ai_light 0.33원/턴 기준)
    baseline_miss_krw = total * 1.27
    hybrid_miss_krw = decision_cost_krw + buckets["light"] * 0.33 + buckets["full_gemini"] * 1.27
    saving_miss_pct = (1.0 - hybrid_miss_krw / baseline_miss_krw) * 100 if baseline_miss_krw > 0 else 0.0

    print(f"\n=== Decision 2 평가 결과 [{args.split.upper()}] ({total}건, {elapsed:.1f}초) ===")
    print(
        f"정답(OK): {counts['ok']}건 ({counts['ok'] / total:.1%}) | "
        f"예상외 폴백(PASSED): {counts['passed']}건 ({counts['passed'] / total:.1%}) | "
        f"오분류(WRONG): {counts['wrong']}건 ({counts['wrong'] / total:.1%}) | "
        f"오류: {counts['error']}건"
    )
    print(
        f"처리 티어: 3.1 0회(SENTENCE/APP/직접) {buckets['zero_gemini']}건 ({buckets['zero_gemini'] / total:.1%}) | "
        f"3.1 경량(LIGHT) {buckets['light']}건 ({buckets['light'] / total:.1%}) | "
        f"3.1 풀호출(PASSED) {buckets['full_gemini']}건 ({buckets['full_gemini'] / total:.1%})"
    )
    print(
        f"총 Decision 토큰: {total_tokens:,} (평균 {total_tokens // max(1, total):,}/건) | "
        f"Decision 비용: {decision_cost_krw:.2f}원 | "
        f"3.1 단독 대비 추정 절감(캐시미스 기준): {saving_miss_pct:.1f}%\n"
    )

    print(f"{'그룹':<18} {'전체':>4} {'OK':>5} {'PASSED':>7} {'WRONG':>6} {'정답률':>7}")
    print("-" * 53)
    for group in dict.fromkeys(c.group for c in selected):
        g = by_group[group]
        print(
            f"{group:<18} {g['total']:>4} {g['ok']:>5} {g['passed']:>7} {g['wrong']:>6} {g['ok'] / g['total']:>6.1%}"
        )

    for label, target in (("❌ 오분류 (WRONG)", "wrong"), ("⚠️ 예상외 폴백 (PASSED)", "passed"), ("💥 오류 (ERROR)", "error")):
        items = [(c, r, d) for c, r, s, d in results if s == target]
        if not items:
            continue
        print(f"\n{label} ({len(items)}건)")
        print("-" * 74)
        for case, res, detail in items:
            print(f"[{case.group}] \"{case.message}\" (campus={case.campus}) -> {detail}")
            print(f"    answers: {_summarize_answers(res.answers)}")

    if args.show_all:
        print("\n✅ 정답 (OK)")
        print("-" * 74)
        for case, res, status, _ in results:
            if status == "ok":
                tag = res.routed.tool if res.routed else "PASSED"
                print(f"[{case.group}] \"{case.message}\" -> {tag}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
