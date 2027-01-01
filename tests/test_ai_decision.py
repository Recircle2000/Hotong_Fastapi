import asyncio
import base64
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)
os.environ["REDIS_ENABLED"] = "false"
# .env에 진짜 키가 있어도 테스트가 유료 API를 부르지 않게 한다.
os.environ["AI_DECISION_CREDENTIALS_FILE"] = os.environ["AI_DECISION_CREDENTIALS_B64"] = ""

from schemas.ai import AiChatRequest, AiHistoryMessage  # noqa: E402
from services import ai_chat, ai_decision, ai_guard, ai_question_stats  # noqa: E402
from services.ai_decision import DecisionResult, RoutedQuestion, route_question, understand_question  # noqa: E402
from services.ai_gemini import GeminiFunctionCall, GeminiTurnResult  # noqa: E402
from services.ai_sentences import write_ride_answer  # noqa: E402
from services.ai_tools import ToolExecutionResult, verify_answer_against_cards  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 28, 13, 0, tzinfo=KST)  # 월요일

DEFAULTS = {
    "kind": "shuttle", "two": 0.02, "ask": "ride", "origin": "unsaid", "destination": "unsaid", "day": "today",
    "time_role": "none", "pick": "next", "hour": "unsaid", "minute": "m00", "topic": "other", "link": "change",
}


def answers(low: tuple[str, ...] = (), **chosen) -> dict:
    out = {}
    for key, value in (DEFAULTS | chosen).items():
        confidence = 0.5 if key in low else 0.95
        out[key] = {"noul": value, "confidence": confidence} if key == "two" else {"choice": value, "confidence": confidence}
    return out


def route(message: str, *, low=(), campus="아산", now=NOW, allow_ask=False, local=True, taxi=True, **chosen):
    routed = route_question(
        answers(low, **chosen),
        message=message,
        campus=campus,
        now=now,
        allow_ask=allow_ask,
        allow_local_lookup=local,
        allow_taxi_lookup=taxi,
    )
    if routed is None:
        return None
    if routed.tool in ("ask_user", ai_decision.OFF_TOPIC_TOOL):
        return routed.tool, routed.args, routed.direct_answer
    args = dict(routed.args)
    assert args.pop("needsMore") is False
    return routed.tool, args, routed.asks_ride_time


def talk(*turns: tuple[str, str]) -> list[AiHistoryMessage]:
    return [
        AiHistoryMessage(role=role, text=text) for pair in turns for role, text in zip(("user", "assistant"), pair)
    ]


SHUTTLE_TALK = (
    "내일 오후 3시 이후 천안역 가는 셔틀 알려줘",
    "내일 15:00 이후 아산캠퍼스에서 천안역 가는 첫 셔틀은 15:20에 출발해 15:53에 도착해요.",
)
SHUTTLE_SHOWN = "셔틀 아산캠퍼스→천안역(내일 · 12월 29일(화)): 15:20→15:53, 16:00→16:33"


class TestFollowUpQuestion(unittest.TestCase):
    BASE = {"origin": "asan_campus", "destination": "cheonan", "day": "tomorrow", "hour": "h15"}

    def route(self, message, *turns, low=(), context=SHUTTLE_SHOWN, now=NOW, **chosen) -> RoutedQuestion | None:
        return route_question(
            answers(low, **(self.BASE | chosen)),
            message=message,
            campus="아산",
            now=now,
            history=talk(*(turns or (SHUTTLE_TALK,))),
            recent_context=context,
            allow_local_lookup=True,
            allow_taxi_lookup=True,
        )

    def test_conditions_are_inherited(self) -> None:
        routed = self.route("모레는?", day="after_tomorrow", time_role="depart")
        self.assertEqual(
            routed.args,
            {"origin": "아산캠퍼스", "destination": "천안역", "date": "2026-12-30", "afterTime": "15:00", "needsMore": False},
        )
        # 이전 챗봇 답("15:00 이후 첫 셔틀은...") 때문에 pick=first로 잘못 이어받아도 시각을 보존해 next로 복원한다.
        routed = self.route("모레는?", day="after_tomorrow", time_role="depart", pick="first")
        self.assertEqual((routed.pick, routed.args["afterTime"]), ("next", "15:00"))
        # 도구가 날짜와 막차를 읽을 수 있게 덧붙인다. 막차에는 앞에서 말한 시각이 필요 없다.
        routed = self.route("막차는?", pick="last")
        self.assertEqual(routed.tool_message, "2026-12-29 막차 막차는?")
        self.assertNotIn("afterTime", routed.args)
        for link in ("after_shown", "change"):
            self.assertEqual(self.route("막차는?", pick="last", low=("time_role",), link=link).tool_message, "2026-12-29 막차 막차는?")
        self.assertIsNone(self.route("5시 이후 막차는?", pick="last", low=("time_role",)))
        last = ("내일 천안역 막차 전철 몇 시야?", "내일 천안역 막차는 상행은 23:40 병점행이에요.")
        self.assertIn("막차", self.route("셔틀은?", last, pick="last", hour="unsaid").tool_message)

    def test_named_day_is_inherited(self) -> None:
        friday = ("금요일에 천안역 가는 셔틀 있어?", "1월 1일(금)은 셔틀이 없어요.")
        self.assertEqual(self.route("천안아산역은?", friday, day="other", hour="unsaid").args["date"], "2027-01-01")
        self.assertIsNone(self.route("그날은?", day="other", hour="unsaid"))

    def test_next_of_shown_ride(self) -> None:
        routed = self.route("그 다음 차는?", link="after_shown", low=("time_role",))
        self.assertEqual((routed.args["afterTime"], routed.follows_shown), ("15:21", True))
        # 어느 차를 보여 줬는지 모르거나 두 방향을 함께 보여 줬으면 넘긴다.
        self.assertIsNone(self.route("그 다음 차는?", link="after_shown", context=""))
        self.assertIsNone(self.route("그 다음 차는?", link="after_shown", context=SHUTTLE_SHOWN.replace("15:20", "14:20")))
        subway = ("내일 천안역 전철", "내일 천안역 첫 열차는 상행은 13:12 구로행, 하행은 13:20 신창행이에요.")
        self.assertIsNone(
            self.route("그 다음은?", subway, kind="subway", link="after_shown",
                       context="지하철 천안역(평일): 상행 13:12(구로), 하행 13:20(신창)")
        )
        # 그사이 다음 차 시각도 지났으면 지금부터 찾는다.
        today = ("천안역 가는 셔틀", "아산캠퍼스에서 천안역 가는 다음 셔틀은 12:50에 출발해 13:23에 도착해요.")
        shown = "셔틀 아산캠퍼스→천안역(오늘 · 12월 28일(월)): 12:50→13:23"
        self.assertNotIn("afterTime", self.route("그 다음은?", today, day="today", link="after_shown", context=shown).args)

    def test_uncertain_follow_ups_are_passed_on(self) -> None:
        self.assertIsNone(self.route("내려서 지하철 타려면?", kind="subway", link="connect"))
        self.assertIsNone(self.route("그 전 차는?", link="before_shown"))
        self.assertIsNone(self.route("천안아산역은?", destination="cheonan_asan"))  # 15시를 이어받을지 엇갈린다.
        self.assertIsNone(self.route("또 있어?", low=("link",), hour="unsaid"))
        self.assertIsNone(self.route("막차는?", pick="next"))
        commuter = ("통학버스 어디서 타?", "확인된 안내가 없어요.")
        self.assertIsNone(self.route("얼마야?", commuter, kind="guide", topic="shuttle_fare"))
        up = ("천안역 상행 전철", "천안역 상행 다음 열차는 13:12 구로행이에요.")
        self.assertIsNone(self.route("막차는?", up, kind="subway", destination="unsaid", pick="last"))

    def test_words_of_earlier_questions_are_used(self) -> None:
        ktx = ("내일 용산 가는 KTX", "내일 천안아산역에서 첫 열차는 05:40 KTX예요.")
        routed = self.route("막차는?", ktx, SHUTTLE_TALK, kind="train", origin="unsaid", destination="seoul", pick="last")
        self.assertEqual((routed.args["destination"], routed.args["trainType"]), ("용산역", "KTX"))
        self.assertIn("KTX", routed.tool_message)
        about_train = {"kind": "train", "origin": "unsaid", "destination": "seoul", "pick": "first"}
        self.assertEqual(self.route("아까 그 기차 첫차는?", ktx, SHUTTLE_TALK, **about_train).args["trainType"], "KTX")
        self.assertIsNone(self.route("다른 기차 첫차는?", ktx, **about_train))

    def test_weather_does_not_inherit_shuttle_places(self) -> None:
        rain = "날씨 천안캠퍼스(내일): 0~5°C 맑음"
        self.assertNotIn("campus", self.route("그때 비 와?", kind="weather", time_role="depart").args)
        self.assertNotIn("campus", self.route("내일 비 와?", kind="weather", destination="seoul").args)
        self.assertIsNone(self.route("서울은 비 와?", kind="weather", destination="seoul"))
        self.assertIsNone(self.route("부산은?", kind="weather", destination="elsewhere"))
        self.assertEqual(self.route("모레는?", kind="weather", day="after_tomorrow", context=rain).args["campus"], "천안")
        self.assertEqual(self.route("아산은?", kind="weather", context=rain).args["campus"], "아산")


class TestWeatherArea(unittest.TestCase):
    def test_area_in_the_question_wins_over_default_campus(self) -> None:
        for message, expected in (("아산캠퍼스 날씨 어때?", "아산"), ("천캠 비 와?", "천안"), ("비 와?", None)):
            self.assertEqual(route(message, kind="weather", campus="천안")[1].get("campus"), expected)
        self.assertEqual(route("천안역 비 와?", kind="weather", origin="cheonan", campus="아산")[1].get("campus"), "천안")
        self.assertEqual(route("아산역 날씨", kind="weather", origin="asan_station", campus="천안")[1].get("campus"), "아산")
        self.assertIsNone(route("아산이랑 천안 날씨", kind="weather"))


class TestDescribeRoute(unittest.TestCase):
    def test_conditions_in_one_line(self) -> None:
        day = "2026-12-29"
        for routed, expected in (
            (RoutedQuestion("get_shuttle", {"origin": "아산캠퍼스", "destination": "천안역", "date": day}, pick="last"),
             "셔틀 · 내일 · 아산캠퍼스 → 천안역 · 막차"),
            (RoutedQuestion("get_shuttle", {"destination": "천안역", "date": day, "afterTime": "15:21"}, follows_shown=True),
             "셔틀 · 내일 · 천안역 방면 · 방금 본 차의 다음 차"),
            (RoutedQuestion("get_train", {"destination": "서울", "trainType": "KTX", "date": "2026-12-30", "arriveBy": "09:00"}),
             "KTX · 12월 30일(수) · 서울 방면 · 09:00까지 도착"),
            (RoutedQuestion("get_subway", {"stationName": "천안역", "direction": "상행", "date": "2026-12-28"}),
             "지하철 · 오늘 · 천안역 출발 · 상행"),
            (RoutedQuestion("get_weather", {"campus": "천안", "date": day, "time": "15:00"}), "날씨 · 내일 · 천안캠퍼스 · 15:00 예보"),
            (RoutedQuestion("get_campus_guide", {"topic": "shuttle_fare"}), "이용 안내"),
            (RoutedQuestion("get_city_bus", {"useCurrentLocation": True, "destination": "학교"}), "시내버스 · 학교 방면"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(ai_decision.describe_route(routed, NOW), expected)


class TestDateWithWrongYear(unittest.TestCase):
    def test_past_iso_date_of_this_year_is_next_year(self) -> None:
        for text, expected in (("2026-01-01", date(2027, 1, 1)), ("2026-12-20", date(2026, 12, 20)), ("2027-01-01", date(2027, 1, 1))):
            self.assertEqual(ai_decision.resolve_korean_date(text, NOW).target_date, expected)


class TestRouteQuestion(unittest.TestCase):
    def test_shuttle(self) -> None:
        self.assertEqual(
            route("내일 9시까지 아캠 도착하는 셔틀", destination="asan_campus", day="tomorrow", time_role="arrive", hour="h09"),
            ("get_shuttle", {"destination": "아산캠퍼스", "date": "2026-12-29", "arriveBy": "09:00"}, True),
        )
        self.assertEqual(
            route("금요일 저녁 7시 반쯤 학교에서 터미널 가는 셔틀", campus="천안", origin="campus", destination="terminal",
                  day="other", time_role="depart", hour="h19", minute="m30"),
            ("get_shuttle", {"origin": "천안캠퍼스", "destination": "천안터미널", "date": "2027-01-01", "afterTime": "19:30"}, True),
        )
        # 시각이 아닌 답을 원하면 조회만 하고 문장은 모델이 쓴다.
        self.assertFalse(route("오늘 셔틀 왜 없어?", ask="other")[2])
        self.assertFalse(route("셔틀 있어?", low=("ask",))[2])
        self.assertFalse(route("내일 5시 전에 떠나는 셔틀", day="tomorrow", time_role="before", hour="h17")[2])

    def test_relative_time_is_calculated_by_server(self) -> None:
        message = "30분 뒤에 천안역 가는 셔틀"
        for role, hour in (("depart", "h13"), ("none", "unsaid")):
            _, args, _ = route(message, destination="cheonan", time_role=role, hour=hour)
            self.assertEqual(args["afterTime"], "13:30")

    def test_subway_direction(self) -> None:
        def direction(message="천안역 전철", **chosen):
            routed = route(message, **({"kind": "subway", "origin": "cheonan"} | chosen))
            return routed and routed[1]["direction"]

        self.assertEqual(direction(destination="seoul"), "상행")
        self.assertEqual(direction(destination="cheonan_asan"), "하행")
        self.assertEqual(direction(origin="asan_station", destination="cheonan"), "상행")
        self.assertEqual(direction(), "양방향")
        self.assertEqual(direction("천안역 하행"), "하행")
        self.assertIsNone(direction(destination="terminal"))
        self.assertIsNone(direction(origin="asan_station", destination="cheonan_asan"))
        self.assertIsNone(direction(origin="unsaid", destination="cheonan"))
        self.assertIsNone(direction("내일 9시까지", destination="seoul", day="tomorrow", time_role="arrive", hour="h09"))

    def test_train(self) -> None:
        self.assertEqual(
            route("서울역 가는 KTX 막차", kind="train", destination="seoul", pick="last"),
            ("get_train", {"destination": "서울역", "trainType": "KTX", "pick": "last", "date": "2026-12-28"}, True),
        )
        self.assertEqual(route("용산 가는 기차", kind="train", destination="seoul")[1]["trainType"], "전체")
        self.assertEqual(route("KTX나 무궁화호", kind="train", destination="seoul")[1]["trainType"], "전체")
        self.assertIsNone(route("KTX 말고 무궁화호", kind="train", destination="seoul"))
        self.assertIsNone(route("부산 가는 KTX", kind="train", destination="elsewhere"))

    def test_questions_answered_with_guides_weather_and_notices(self) -> None:
        self.assertEqual(route("셔틀 얼마야?", kind="guide", topic="shuttle_fare"), ("get_campus_guide", {"topic": "shuttle_fare"}, False))
        self.assertEqual(
            route("천안역 셔틀 타는 곳", low=("destination",), kind="guide", topic="shuttle_stations", origin="cheonan", destination="cheonan")[1],
            {"topic": "shuttle_stations", "stationName": "천안역"},
        )
        self.assertEqual(
            route("천안역에서 학교 셔틀버스 타는 곳", kind="guide", topic="shuttle_stations", origin="cheonan", destination="campus")[1],
            {"topic": "shuttle_stations", "stationName": "천안역"},
        )
        self.assertIsNone(route("아캠 가는 셔틀 어디서 타?", kind="guide", topic="shuttle_stations", destination="asan_campus"))
        self.assertIsNone(route("도서관 몇 시까지야?", kind="guide"))
        self.assertEqual(
            route("내일 7시쯤 천캠 날씨", kind="weather", day="tomorrow", origin="cheonan_campus", hour="h07")[1],
            {"campus": "천안", "date": "2026-12-29", "time": "07:00"},
        )
        self.assertIsNone(route("서울 날씨", kind="weather", destination="seoul"))
        self.assertIsNone(route("서울 날씨 어때?", kind="weather"))
        self.assertIsNone(route("대전 날씨 알려줘", kind="weather"))
        self.assertEqual(route("천안역 전철", kind="subway", origin="cheonan", destination="cheonan")[1]["stationName"], "천안")
        self.assertEqual(route("천안역 셔틀", origin="cheonan", destination="cheonan")[1]["destination"], "천안역")
        self.assertEqual(route("금욜 천캠에서 천안역 셔틀", origin="cheonan_campus", destination="cheonan", day="other")[1]["date"], "2027-01-01")
        self.assertEqual(route("용산 가는 케텍스 막차", kind="train", destination="seoul", pick="last")[1]["trainType"], "KTX")
        self.assertIsNone(route("수업 끝나고 천안역 가는 셔틀", destination="cheonan"))
        self.assertEqual(route("새 공지", kind="notice_latest"), ("get_notices", {}, False))
        self.assertIsNone(route("방학 공지", kind="notice_topic"))

    def test_questions_the_app_answers(self) -> None:
        self.assertEqual(
            route("24번 언제 와?", kind="city_bus")[:2], ("get_city_bus", {"useCurrentLocation": True, "campus": "천안"})
        )
        self.assertEqual(route("학교 가는 버스", kind="city_bus", destination="campus")[1]["destination"], "학교")
        self.assertIsNone(route("24번 언제 와?", kind="city_bus", local=False))
        self.assertIsNone(route("24번 막차", kind="city_bus", pick="last"))
        self.assertIsNone(route("각원사에서 24번", kind="city_bus", origin="elsewhere"))
        # 장소를 하나만 말한 택시팟은 그곳에서 출발하는 것으로 본다.
        taxi = {"kind": "taxi", "origin": "cheonan_asan", "destination": "cheonan_asan", "time_role": "depart", "hour": "h18"}
        self.assertEqual(
            route("6시쯤 천안아산역 택시 같이 탈 사람", **taxi)[1],
            {"departure": "천안아산역", "date": "2026-12-28", "time": "18:00"},
        )
        self.assertIsNone(route("6시쯤 천안아산역 택시 같이 탈 사람", taxi=False, **taxi))

    def test_colloquial_pick_and_direct_unclear_other(self) -> None:
        # 원문에 "막차"가 없어도 확신도가 높으면 통과하고 도구에 "막차"를 붙여 넘긴다.
        routed = route_question(answers(pick="last"), message="셔틀 언제 끊겨?", campus="아산", now=NOW)
        self.assertIsNotNone(routed)
        self.assertEqual((routed.tool, routed.pick, routed.tool_message), ("get_shuttle", "last", "막차 셔틀 언제 끊겨?"))
        # 확신도가 기준(0.85) 미만이면 기존 Gemini에 넘긴다.
        mid_pick = answers(pick="last")
        mid_pick["pick"]["confidence"] = 0.80
        self.assertIsNone(route_question(mid_pick, message="셔틀 언제 끊겨?", campus="아산", now=NOW))

        # 수단 누락(unclear)은 allow_ask=True이고 확신도가 높을 때 ask_user로 바로 응답한다.
        unclear = route("막차 몇 시야?", kind="unclear", allow_ask=True)
        self.assertEqual(unclear[0], "ask_user")
        self.assertEqual(unclear[1]["options"], ["셔틀", "시내버스", "1호선 지하철", "기차"])
        self.assertIsNone(route("막차 몇 시야?", kind="unclear", allow_ask=False))
        mid_unclear = answers(kind="unclear")
        mid_unclear["kind"]["confidence"] = 0.80
        self.assertIsNone(route_question(mid_unclear, message="막차 몇 시야?", campus="아산", now=NOW, allow_ask=True))

        # 범위 외(other)는 확신도 0.90+이고 학교·교통 키워드가 없을 때만 고정 안내로 응답한다.
        off = route("시 한 편 써줘", kind="other")
        self.assertEqual(off, (ai_decision.OFF_TOPIC_TOOL, {}, ai_decision.OFF_TOPIC_ANSWER))
        self.assertIsNone(route("호서대 시 한 편 써줘", kind="other"))
        self.assertIsNone(route("기숙사 통금 몇 시야?", kind="other"))
        self.assertIsNone(route("등록금 납부 기간 언제야?", kind="other"))
        mid_other = answers(kind="other")
        mid_other["kind"]["confidence"] = 0.85
        self.assertIsNone(route_question(mid_other, message="시 한 편 써줘", campus="아산", now=NOW))

    def test_uncertain_questions_are_passed_on(self) -> None:
        self.assertIsNotNone(route("셔틀 언제야"))
        cases = [
            ("셔틀 언제야", {"low": ("destination",)}),
            ("셔틀이랑 기차", {"two": 0.98}),
            ("셔틀이랑 기차", {"low": ("two",)}),
            ("막차 몇 시야?", {"kind": "unclear"}),
            ("호서대 시 한 편 써줘", {"kind": "other"}),
            ("새로 생긴 종류", {"kind": "unknown"}),
            ("온양 가는 셔틀", {"destination": "elsewhere"}),
            ("서울 가는 셔틀", {"destination": "seoul"}),
            ("셔틀 시간표 전부", {}),
            # 원문과 모델이 날짜나 첫차·막차를 다르게 읽음
            ("내일 셔틀", {"day": "today"}),
            ("크리스마스 셔틀", {"day": "other"}),
            ("셔틀 막차", {"pick": "next"}),
            ("마지막 거 셔틀", {"pick": "last", "low": ("pick",)}),
            # 시각을 믿을 수 없음
            ("내일 저녁 셔틀", {"day": "tomorrow"}),
            ("내일 5시에서 7시 사이 셔틀", {"day": "tomorrow", "time_role": "depart", "hour": "h17"}),
            ("7시 셔틀", {}),
            ("17:39 셔틀", {"time_role": "depart", "hour": "h17", "minute": "other"}),
            ("7시 셔틀", {"time_role": "depart", "hour": "h19", "low": ("hour",)}),
            ("9시 셔틀", {"time_role": "depart", "hour": "h09"}),
            ("내일 밤 12시 셔틀", {"day": "tomorrow", "time_role": "depart", "hour": "h00"}),
            ("수업 끝나고 셔틀", {"time_role": "depart"}),
        ]
        for message, chosen in cases:
            with self.subTest(message=message, chosen=chosen):
                self.assertIsNone(route(message, **chosen))
        self.assertIsNotNone(route("지금 셔틀", time_role="depart", low=("hour",)))


class TestUnderstandQuestion(unittest.TestCase):
    def setUp(self) -> None:
        ai_decision._session.paused_until = 0.0
        ai_decision._session.consecutive_failures = 0
        self.addCleanup(setattr, ai_decision._session, "paused_until", 0.0)
        self.addCleanup(setattr, ai_decision._session, "consecutive_failures", 0)

    def ask(self):
        return asyncio.run(understand_question(message="셔틀 언제야", campus="아산", now=NOW))

    def test_off_without_credentials(self) -> None:
        with patch.object(ai_decision, "_ask", new=AsyncMock()) as api:
            self.assertEqual(self.ask(), DecisionResult())
        api.assert_not_awaited()

    def test_key_is_read_from_env_or_file(self) -> None:
        def encoded(name: str) -> str:
            return base64.b64encode(json.dumps({"project_id": name}).encode()).decode()

        with patch.dict(os.environ, {"AI_DECISION_CREDENTIALS_B64": encoded("env")}):
            self.assertTrue(ai_decision.is_decision_enabled())
            self.assertEqual(ai_decision._read_key(), {"project_id": "env"})
            with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
                file.write('{"project_id": "file"}')
                file.flush()
                with patch.dict(os.environ, {"AI_DECISION_CREDENTIALS_FILE": file.name}):
                    self.assertEqual(ai_decision._read_key(), {"project_id": "file"})

    def test_broken_key_falls_back_without_exposing_it(self) -> None:
        with (
            patch.dict(os.environ, {"AI_DECISION_CREDENTIALS_B64": "secret-but-broken"}),
            patch.object(ai_decision, "_session", ai_decision._Session()),
            self.assertLogs(ai_decision.logger, "WARNING") as logs,
        ):
            self.assertEqual(self.ask(), DecisionResult())
        self.assertNotIn("secret", "".join(logs.output))

    def test_request_and_failure_pause(self) -> None:
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            if len(sent) > 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"answers": answers(), "usage": {"total_input_tokens": 1900}})

        real_client = httpx.AsyncClient
        with (
            patch.dict(os.environ, {"AI_DECISION_CREDENTIALS_FILE": "/key.json"}),
            patch.object(ai_decision._session, "token", return_value=("token", "my-project")),
            patch.object(ai_decision.httpx, "AsyncClient", lambda **k: real_client(transport=httpx.MockTransport(handler), **k)),
        ):
            result = self.ask()
            self.assertEqual((result.routed.tool, result.input_tokens), ("get_shuttle", 1900))
            with self.assertLogs(ai_decision.logger, "WARNING") as logs:
                for _ in range(ai_decision._MAX_CONSECUTIVE_FAILURES):
                    self.assertEqual(self.ask(), DecisionResult())
            self.assertNotIn("my-project", "".join(logs.output))
            self.assertEqual(self.ask(), DecisionResult())  # 연속 실패 후 잠시 부르지 않는다.
        self.assertEqual(len(sent), 1 + ai_decision._MAX_CONSECUTIVE_FAILURES)
        body = json.loads(sent[0].content)
        self.assertEqual(set(body["questions"]), set(DEFAULTS) - {"link", "time_role", "hour", "minute"})
        self.assertTrue(body["input"].endswith("셔틀 언제야"))

    def test_clock_questions_only_sent_when_needed(self) -> None:
        no_clock = ai_decision._build_request("천안역 가는 셔틀 막차", NOW, ())
        with_clock = ai_decision._build_request("오후 3시 천안역 셔틀", NOW, ())
        with_noon = ai_decision._build_request("정오 천안역 셔틀", NOW, ())
        self.assertEqual(set(no_clock["questions"]), set(DEFAULTS) - {"link", "time_role", "hour", "minute"})
        self.assertEqual(set(with_clock["questions"]), set(DEFAULTS) - {"link"})
        self.assertEqual(set(with_noon["questions"]), set(DEFAULTS) - {"link"})
        # time_role이 생략된 응답에서도 상대 시간("30분 뒤")과 막차는 정상 라우팅되고, "도착"은 안전 폴백된다.
        slim = {k: v for k, v in answers(destination="cheonan").items() if k not in ("time_role", "hour", "minute")}
        routed = route_question(slim, message="30분 뒤에 천안역 가는 셔틀", campus="아산", now=NOW)
        self.assertEqual(routed.args["afterTime"], "13:30")
        self.assertIsNone(route_question(slim, message="30분 뒤에 천안역 도착하는 셔틀", campus="아산", now=NOW))

    def test_follow_up_request_has_last_three_turns(self) -> None:
        body = ai_decision._build_request("막차는?", NOW, talk(("옛 질문", "옛 답"), *[SHUTTLE_TALK] * 3))
        self.assertEqual(set(body["questions"]), set(DEFAULTS))
        self.assertEqual(body["input"].count("천안역 가는 셔틀 알려줘"), 3)
        self.assertNotIn("옛 질문", body["input"])
        self.assertIn("이전 대화의 것을 그대로", body["questions"]["day"]["instructions"])
        self.assertNotIn("이전 대화", json.dumps(ai_decision._QUESTIONS, ensure_ascii=False))

    def test_cost_is_counted_as_equal_price_input(self) -> None:
        tokens = ai_guard.decision_tokens_as_input(2000)
        self.assertEqual(tokens, 800)
        self.assertAlmostEqual(ai_guard.estimate_cost_krw(input_tokens=tokens), 0.29)


def shuttle_card(rides=(("18:30", "19:03", None),), label="내일 · 12월 29일(화)", **extra) -> dict:
    journeys = [
        {"departureTime": d, "arrivalTime": a, "routeName": "순환", "isLastBus": False} | ({"minutesLeft": m} if m else {})
        for d, a, m in rides
    ]
    return {
        "type": "shuttle_journey", "origin": "아산캠퍼스", "destination": "천안역", "dateLabel": label,
        "scheduleType": "평일", "journeys": journeys, "intent": "next", "lastDeparture": "18:30",
    } | extra


class TestRideAnswer(unittest.TestCase):
    TODAY = "오늘 · 12월 28일(월)"

    def write(self, card: dict, **payload) -> str | None:
        text = write_ride_answer(ToolExecutionResult(payload=payload, card=card), NOW)
        if text is not None:
            self.assertEqual(verify_answer_against_cards(text, [card])[1:], (False, None), text)
        return text

    def test_shuttle(self) -> None:
        route_words = "아산캠퍼스에서 천안역 가는"
        self.assertEqual(self.write(shuttle_card(intent="last")), f"내일 {route_words} 셔틀 막차는 18:30에 출발해 19:03에 도착해요.")
        self.assertEqual(
            self.write(shuttle_card(afterTime="15:00")), f"내일 15:00 이후 {route_words} 첫 셔틀은 18:30에 출발해 19:03에 도착해요."
        )
        card = shuttle_card([("13:20", "13:50", 20)], self.TODAY)
        card["journeys"][0]["isLastBus"] = True
        self.assertEqual(
            self.write(card), f"{route_words} 다음 셔틀은 13:20에 출발해 13:50에 도착해요. 20분 남았어요. 이 셔틀이 막차예요."
        )
        self.assertEqual(
            self.write(shuttle_card(arriveBy="19:10", intent="arriveBy")),
            "내일 19:10까지 천안역에 도착하려면 아산캠퍼스에서 늦어도 18:30 셔틀을 타야 해요. 19:03에 도착해요.",
        )
        # 오늘 첫차가 이미 떠났으면 모델이 쓴다.
        self.assertIsNone(self.write(shuttle_card(label=self.TODAY, intent="first")))

    def test_next_of_shown_shuttle(self) -> None:
        result = ToolExecutionResult(payload={}, card=shuttle_card((("16:00", "16:33", None),), afterTime="15:21"))
        self.assertEqual(
            write_ride_answer(result, NOW, is_follow_up=True, follows_shown=True),
            "내일 아산캠퍼스에서 천안역 가는 다음 셔틀은 16:00에 출발해 16:33에 도착해요.",
        )

    def test_shuttle_without_rides(self) -> None:
        self.assertEqual(
            self.write(shuttle_card((), lastDeparture=None), dayKind="공휴일(성탄절)"),
            "내일은 공휴일(성탄절)이라 아산캠퍼스에서 천안역 가는 셔틀이 없어요.",
        )
        self.assertEqual(
            self.write(shuttle_card((), afterTime="20:00")),
            "내일 20:00 이후에는 아산캠퍼스에서 천안역 가는 셔틀이 없어요. 막차는 18:30에 출발해요.",
        )
        self.assertEqual(
            self.write(shuttle_card((), self.TODAY)), "오늘 아산캠퍼스에서 천안역 가는 셔틀은 모두 끝났어요. 막차는 18:30이었어요."
        )

    def test_shuttle_departures(self) -> None:
        card = {
            "type": "shuttle_departures", "campus": "아산", "dateLabel": "1월 2일(토)", "intent": "next",
            "departures": [{"departureTime": "09:00", "routeName": "아캠 → 천캠", "isLastBus": False}],
        }
        self.assertEqual(
            self.write(card), "1월 2일(토) 아산캠퍼스에서 출발하는 첫 셔틀은 09:00에 떠나는 아캠 → 천캠 노선이에요."
        )

    def test_subway(self) -> None:
        up = {"departureTime": "10:03", "destination": "구로", "isExpress": True}
        down = {"departureTime": "10:11", "destination": "신창", "isExpress": False}

        def card(day_type="평일", **trains):
            return {"type": "subway", "stationName": "천안", "dayType": day_type, "trainsByDirection": trains}

        tomorrow = {"date": "2026-12-29(화)"}
        self.assertEqual(
            self.write(card(상행=[up]) | {"afterTime": "10:00"}, **tomorrow),
            "내일 10:00 이후 천안역 상행 첫 열차는 10:03 구로행 급행이에요.",
        )
        self.assertEqual(
            self.write(card(상행=[up], 하행=[down]) | {"intent": "last"}, **tomorrow),
            "내일 천안역 막차는 상행은 10:03 구로행 급행, 하행은 10:11 신창행이에요.",
        )
        self.assertTrue(self.write(card("주말", 상행=[up]), date="2027-01-01(금)").endswith("공휴일이라 주말 시간표로 운행해요."))
        soon = card(상행=[up | {"minutesLeft": 5}])
        self.assertEqual(self.write(soon), "천안역 상행 다음 열차는 10:03 구로행 급행이에요. 5분 남았어요.")
        self.assertIsNone(self.write(soon, realtimeArrivals=[{"message": "전역 출발"}]))
        self.assertIsNone(self.write(card(), **tomorrow))

    def test_train(self) -> None:
        def ride(dep, arr, kind="KTX", tourist=False, **extra):
            return {"departureTime": dep, "arrivalTime": arr, "destination": "서울", "kind": kind, "isTourist": tourist} | extra

        def card(*stations, **extra):
            return {
                "type": "train", "dateLabel": "내일 · 12월 29일(화)", "intent": "next",
                "stations": [{"station": name, "trains": trains} for name, trains in stations],
            } | extra

        self.assertEqual(
            self.write(card(("천안아산", [ride("22:50", "23:28")]), intent="last")),
            "내일 천안아산역에서 막차는 22:50 KTX예요. 서울에 23:28 도착해요.",
        )
        two_stops = ride("17:39", "18:16", destination="용산", laterStops=[{"station": "서울", "arrivalTime": "18:23"}])
        self.assertEqual(
            self.write(card(("천안아산", [two_stops]), ("천안", [ride("18:12", "19:25", "무궁화호")]), afterTime="17:30")),
            "내일 17:30 이후 첫 열차는 천안아산역에서 17:39 KTX(용산 18:16, 서울 18:23 도착), "
            "천안역에서 18:12 무궁화호(서울 19:25 도착)이에요.",
        )
        self.assertEqual(
            self.write(card(("천안", [ride("08:00", "08:50", "관광", True), ride("07:50", "08:59", "무궁화호")]), arriveBy="09:00")),
            "내일 09:00까지 도착하려면 천안역에서 늦어도 07:50 무궁화호를 타야 해요. 서울에 08:59 도착해요.",
        )
        self.assertIsNone(self.write(card(("천안", [ride("08:00", "08:50", "관광", True)]))))
        self.assertIsNone(self.write(card(("천안아산", [ride("06:00", "06:40")]), dateLabel=self.TODAY, intent="first")))


class FakeGemini:
    model = "gemini-3.1-flash-lite"

    def __init__(self, *turns: GeminiTurnResult) -> None:
        self.turns, self.calls = list(turns), []

    async def generate(self, **kwargs) -> GeminiTurnResult:
        self.calls.append(kwargs)
        return self.turns.pop(0)

    async def generate_stream(self, **kwargs):
        yield "result", await self.generate(**kwargs)


def turn(text="", *calls: GeminiFunctionCall) -> GeminiTurnResult:
    return GeminiTurnResult(text, list(calls), [{"text": text}], 100, 0, 10, FakeGemini.model)


class TestEasyQuestionFlow(unittest.TestCase):
    def run_turn(self, routed: RoutedQuestion | None, result: ToolExecutionResult, *turns, stream=True, **request):
        gemini = FakeGemini(*turns)
        execute = AsyncMock(return_value=result)
        understand = AsyncMock(return_value=DecisionResult(routed, 2000))
        req = AiChatRequest(**({"message": "내일 천안역 가는 셔틀 막차"} | request))
        self.used: dict = {}

        def record(_db, **usage):
            self.used = usage
            return 0.0

        async def go():
            if not stream:
                return await ai_chat.run_ai_chat_turn(db=MagicMock(), req=req, gemini_client=gemini, now=NOW)
            return [
                event
                async for event in ai_chat.stream_ai_chat_turn(
                    db=MagicMock(), req=req, gemini_client=gemini, now=NOW, allow_local_lookup=True, allow_taxi_lookup=True
                )
            ]

        with (
            patch.object(ai_chat, "understand_question", understand),
            patch.object(ai_chat, "_execute_tool", execute),
            patch.object(ai_chat, "record_ai_usage", record),
            patch.object(ai_chat, "build_public_cache_key", return_value=(None, 0)),
            patch.object(ai_chat, "get_cached_ai_response", return_value=None),
            patch.object(ai_chat, "is_taxi_enabled", return_value=True),
        ):
            return asyncio.run(go()), SimpleNamespace(gemini=gemini, execute=execute, understand=understand)

    SHUTTLE = RoutedQuestion("get_shuttle", {"destination": "천안역", "needsMore": False}, True)
    FOUND = ToolExecutionResult(payload={"matched": True}, card=shuttle_card(intent="last"))

    def test_ride_time_is_answered_without_gemini(self) -> None:
        events, mocks = self.run_turn(self.SHUTTLE, self.FOUND)
        self.assertEqual([name for name, _ in events], ["step", "step", "card", "step", "delta", "step", "done"])
        self.assertEqual(
            (events[0][1]["id"], events[0][1]["status"], events[0][1]["detail"]),
            ("analyze_intent", "done", "빠른 분류 AI · 셔틀 · 천안역 방면"),
        )
        self.assertNotIn("debug_output", events[0][1])
        self.assertEqual((events[5][1]["id"], events[5][1]["detail"]), ("compose_answer", "시간표 자동 정리"))
        self.assertNotIn("debug_input", events[5][1])
        self.assertIn("셔틀 막차는 18:30", events[-1][1]["text"])
        self.assertEqual(events[-1][1]["usage"]["model"], "gemini-decision-2")
        self.assertEqual(mocks.gemini.calls, [])
        mocks.execute.assert_awaited_once()
        self.assertEqual((self.used["input_tokens"], self.used["output_tokens"]), (800, 0))

        response, mocks = self.run_turn(self.SHUTTLE, self.FOUND, stream=False)
        self.assertIn("셔틀 막차는 18:30", response.text)
        self.assertEqual(mocks.gemini.calls, [])

    def test_other_questions_use_only_the_light_call(self) -> None:
        routed = RoutedQuestion("get_shuttle", {"needsMore": False}, False)
        events, mocks = self.run_turn(routed, self.FOUND, turn("33분 걸려요. 18:30에 출발해요."))
        self.assertEqual(events[-1][1]["text"], "33분 걸려요. 18:30에 출발해요.")
        self.assertEqual([call["tool_declarations"] for call in mocks.gemini.calls], [[]])
        self.assertEqual(self.used["input_tokens"], 900)

    def test_duration_answer_is_not_replaced_with_departure(self) -> None:
        for asks_ride_time, expected in ((False, "33분쯤 걸려요."), (True, "내일 아산캠퍼스에서 천안역 가는 마지막 셔틀은")):
            routed = RoutedQuestion("get_shuttle", {"needsMore": False}, asks_ride_time)
            with patch.object(ai_chat, "write_ride_answer", return_value=None):
                events, _ = self.run_turn(routed, self.FOUND, turn("33분쯤 걸려요."))
            self.assertIn(expected.split(" ")[0], events[-1][1]["text"])
            self.assertEqual(events[-1][1]["corrected"], asks_ride_time)

    def test_unusable_lookup_starts_over_with_gemini(self) -> None:
        failed = ToolExecutionResult(payload={"error": "조회 실패"})
        no_guide = ToolExecutionResult(payload={"mode": "faq", "matched": False})
        guide = RoutedQuestion("get_campus_guide", {"topic": "app_guide", "needsMore": False})
        for routed, result in ((self.SHUTTLE, failed), (guide, no_guide), (None, self.FOUND)):
            with self.subTest(routed=routed):
                events, mocks = self.run_turn(routed, result, turn("다시 확인했어요."))
                step_ids = [data["id"] for name, data in events if name == "step"]
                self.assertEqual(step_ids, ["analyze_intent", "analyze_deep", "analyze_deep", "compose_answer"])
                self.assertIn("done", [name for name, _ in events])
                self.assertTrue(mocks.gemini.calls[0]["tool_declarations"])
                self.assertEqual(len(mocks.gemini.calls[0]["contents"]), 1)

    def test_app_lookup_is_handed_over(self) -> None:
        taxi = RoutedQuestion("find_taxi_party", {"departure": "천안아산역", "time": "18:00", "needsMore": False})
        events, mocks = self.run_turn(taxi, self.FOUND, message="6시쯤 천안아산역 택시팟")
        self.assertEqual([name for name, _ in events], ["step", "local_lookup", "done"])
        self.assertEqual(events[1][1]["args"]["time"], "18:00")
        mocks.execute.assert_not_awaited()
        bus = RoutedQuestion("get_city_bus", {"useCurrentLocation": True, "campus": "천안", "needsMore": False})
        events, _ = self.run_turn(bus, self.FOUND, message="24번 언제 와?")
        self.assertEqual(events[1], ("local_lookup", {"tool": "get_city_bus", "args": {"campus": "천안", "route": "24"}}))

    def test_follow_up_is_answered_with_its_conditions(self) -> None:
        routed = RoutedQuestion(
            "get_shuttle", {"destination": "천안역", "needsMore": False}, True, "2026-12-28 막차 막차는?"
        )
        found = ToolExecutionResult(
            payload={"matched": True}, card=shuttle_card((("18:30", "19:03", 330),), "오늘 · 12월 28일(월)", intent="last")
        )
        for stream in (True, False):
            out, mocks = self.run_turn(routed, found, stream=stream, message="막차는?", history=talk(SHUTTLE_TALK))
            text = out[-1][1]["text"] if stream else out.text
            self.assertTrue(text.startswith("오늘 아산캠퍼스에서 천안역 가는 셔틀 막차는 18:30"), text)
            self.assertEqual(mocks.execute.await_args.kwargs["user_message"], "2026-12-28 막차 막차는?")
            self.assertIn("천안역 가는 셔틀", mocks.execute.await_args.kwargs["history"])
            self.assertEqual(mocks.gemini.calls, [])

    def test_debug_steps_show_who_answered(self) -> None:
        def debug_steps(routed, *turns, **request):
            with patch.dict(os.environ, {"AI_DEBUG_TELEMETRY": "true"}):
                events, _ = self.run_turn(routed, self.FOUND, *turns, include_debug=True, **request)
            return [data for name, data in events if name == "step"]

        steps = debug_steps(self.SHUTTLE)
        self.assertIn("Gemini Decision 2", steps[0]["detail"])
        self.assertEqual((steps[0]["usage"]["model"], steps[0]["usage"]["input_tokens"]), ("gemini-decision-2", 2000))
        self.assertIn("직접 처리", steps[0]["debug_output"])
        self.assertEqual((steps[-1]["label"], steps[-1]["detail"]), ("시간표로 답변 작성 완료", "시간표 템플릿 (LLM 미사용)"))
        self.assertNotIn("usage", steps[-1])
        self.assertNotIn("SYSTEM INSTRUCTION", steps[-1]["debug_input"])

        steps = debug_steps(None, turn("확인했어요."))
        self.assertEqual(
            (steps[0]["label"], steps[0]["status"], steps[0]["detail"]),
            ("1차 의도 분류", "done", "Gemini Decision 2 · 정밀 분석으로 전환"),
        )
        self.assertEqual(steps[0]["usage"]["input_tokens"], 2000)
        self.assertIn("넘김", steps[0]["debug_output"])
        self.assertEqual((steps[2]["id"], steps[2]["status"], steps[2]["detail"]), ("analyze_deep", "done", "Gemini 3.1 Flash-Lite"))
        self.assertEqual((steps[-1]["usage"]["input_tokens"], steps[-1]["usage"]["output_tokens"]), (100, 10))
        self.assertIn("SYSTEM INSTRUCTION", steps[-1]["debug_input"])

        # 릴리즈 빌드(include_debug=False)에서는 친숙한 표시명을 내려주고 debug 필드는 감춘다.
        events, _ = self.run_turn(None, self.FOUND, turn("확인했어요."))
        release_steps = [data for name, data in events if name == "step"]
        self.assertEqual(release_steps[0]["detail"], "빠른 분류 AI · 정밀 분석으로 전환")
        self.assertEqual(release_steps[2]["detail"], "정밀 AI")
        self.assertEqual(release_steps[-1]["detail"], "정밀 AI")
        self.assertTrue(all("debug_input" not in s and "debug_output" not in s for s in release_steps))

    def test_usage_is_counted_per_model_and_handling(self) -> None:
        cases = (
            ("sentence", self.SHUTTLE, self.FOUND, ()),
            ("light", RoutedQuestion("get_shuttle", self.SHUTTLE.args), self.FOUND, (turn("네"),)),
            ("app", RoutedQuestion("find_taxi_party", {"departure": "천안아산역", "needsMore": False}), self.FOUND, ()),
            ("passed", None, self.FOUND, (turn("네"),)),
        )
        for handling, routed, result, turns in cases:
            for stream in (True, False) if handling != "app" else (True,):
                with (
                    self.subTest(handling=handling, stream=stream),
                    patch.object(ai_question_stats, "add_to_counters") as tokens,
                    patch.object(ai_question_stats, "increment_counter") as count,
                ):
                    self.run_turn(routed, result, *turns, stream=stream)
                    self.assertIn(f"reader|{handling}", [c.args[1] for c in count.call_args_list])
                    decision, *gemini = [c.args[1] for c in tokens.call_args_list]
                    self.assertEqual(
                        decision, {"model|gemini-decision-2|questions": 1, "model|gemini-decision-2|input": 2000}
                    )
                    name = ai_chat.get_gemini_model()
                    expected = {f"model|{name}|questions": 1, f"model|{name}|input": 100, f"model|{name}|output": 10}
                    self.assertEqual(gemini, [expected] if turns else [])

    def test_dashboard_reads_usage_per_model(self) -> None:
        from routers.admin_v2 import _serialize_ai_model_usage

        counters = {
            "first|get_shuttle": 9, "reader|sentence": 2, "reader_follow_up|sentence": 1, "reader|passed": 1,
            "model|gemini-decision-2|questions": 4, "model|gemini-decision-2|input": 8000,
            "model|gemini-3.1-flash-lite|questions": 1, "model|gemini-3.1-flash-lite|input": 4000,
            "model|gemini-3.1-flash-lite|cached": 1000, "model|gemini-3.1-flash-lite|output": 100,
        }
        with patch.object(ai_question_stats, "read_counters", return_value=counters):
            models, handling = ai_question_stats.read_monthly_details("2026-12")
        self.assertEqual(handling, {"sentence": 3, "light": 0, "app": 0, "passed": 1})
        rows = {name: _serialize_ai_model_usage(name, amounts) for name, amounts in models.items()}
        self.assertEqual((rows["gemini-decision-2"].question_count, rows["gemini-decision-2"].estimated_cost_krw), (4, 1.16))
        self.assertEqual(rows["gemini-3.1-flash-lite"].cached_input_tokens, 1000)
        self.assertEqual(rows["gemini-3.1-flash-lite"].estimated_cost_krw, 1.34)
        with patch.object(ai_question_stats, "read_counters", return_value=None):
            self.assertIsNone(ai_question_stats.read_monthly_details("2026-12"))

    def test_train_lookup_releases_the_db_while_waiting(self) -> None:
        db, order = MagicMock(), []
        db.rollback.side_effect = lambda: order.append("rollback")

        async def get_train(**_):
            order.append("train")
            return self.FOUND

        with patch.object(ai_chat, "run_get_train", get_train):
            asyncio.run(
                ai_chat._execute_tool(
                    db=db, tool_name="get_train", args={}, default_campus="아산", user_message="셔틀 타고 KTX", now=NOW
                )
            )
        self.assertEqual(order, ["rollback", "train"])

    def test_disconnect_during_lookup_still_records_decision_cost(self) -> None:
        with patch.object(ai_chat, "_look_up_easy_question", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                self.run_turn(self.SHUTTLE, self.FOUND)
        self.assertEqual(self.used["input_tokens"], ai_guard.decision_tokens_as_input(2000))

    def test_direct_off_topic_and_unclear_skip_gemini(self) -> None:
        off_topic = RoutedQuestion(ai_decision.OFF_TOPIC_TOOL, direct_answer=ai_decision.OFF_TOPIC_ANSWER)
        for stream in (True, False):
            out, mocks = self.run_turn(off_topic, self.FOUND, stream=stream, message="시 한 편 써줘")
            text = out[-1][1]["text"] if stream else out.text
            self.assertEqual(text, ai_decision.OFF_TOPIC_ANSWER)
            self.assertEqual(mocks.gemini.calls, [])
            mocks.execute.assert_not_awaited()

        ask_routed = RoutedQuestion(
            "ask_user", {"question": "어떤 교통수단을 찾으시나요?", "options": ["셔틀", "시내버스", "1호선 지하철", "기차"]}
        )
        ask_result = ToolExecutionResult(
            payload={"asked": True},
            clarification={
                "question": "어떤 교통수단을 찾으시나요?",
                "suggestions": [{"label": "셔틀", "prompt": "막차 몇 시야?\n(셔틀)"}],
            },
        )
        for stream in (True, False):
            out, mocks = self.run_turn(ask_routed, ask_result, stream=stream, message="막차 몇 시야?")
            text = out[-1][1]["text"] if stream else out.text
            self.assertEqual(text, "어떤 교통수단을 찾으시나요?")
            self.assertEqual(mocks.gemini.calls, [])
            self.assertTrue(mocks.execute.await_args.kwargs["allow_ask"])

    def test_suggest_tools_prunes_unrelated_schemas(self) -> None:
        # 셔틀 + 기차 환승 질문은 get_shuttle, get_train, ask_user만 추린다.
        suggested = ai_decision.suggest_tools_for_gemini(
            answers(kind="shuttle", two=0.95),
            message="오늘 오후2시에 천안아산역으로 셔틀타고 가면 가장 빠른 기차가 뭐야",
        )
        self.assertEqual(suggested, {"get_shuttle", "get_train", "ask_user"})
        # 수단이 불분명(unclear)하거나 Decision 2 답이 없으면 전체 도구(None)를 유지한다.
        self.assertIsNone(ai_decision.suggest_tools_for_gemini(answers(kind="unclear"), message="천안역 어떻게 가?"))
        self.assertIsNone(ai_decision.suggest_tools_for_gemini({}, message="천안역 셔틀"))

    def test_shuttle_then_train_clarification_stops_without_extra_rounds(self) -> None:
        shuttle_res = ToolExecutionResult(
            payload={"matched": True},
            card=shuttle_card((("15:00", "15:33", 120),), "오늘 · 12월 28일(월)", intent="next"),
        )
        train_ask = ToolExecutionResult(
            payload={"asked": True, "note": "stop"},
            clarification={
                "question": "어디로 가는 열차를 볼까요?",
                "suggestions": [{"label": "서울", "prompt": "셔틀 타고 기차\n(서울)"}],
            },
            detail="서울 · 대전 · 부산 · 광주송정",
        )
        t1 = turn("", GeminiFunctionCall("get_shuttle", {"destination": "천안역", "afterTime": "14:00"}))
        t2 = turn("", GeminiFunctionCall("get_train", {"origin": "천안역", "afterTime": "15:38"}))
        # 만약 루프가 멈추지 않으면 3번째 호출에서 예외가 나도록 2턴만 준다.
        gemini = FakeGemini(t1, t2)
        execute = AsyncMock(side_effect=[shuttle_res, train_ask])
        understand = AsyncMock(return_value=DecisionResult(None, 1700))
        req = AiChatRequest(message="오늘 셔틀 2시에 타고 나가면 천안역에서 탈 수 있는 가장 빠른 기차가 뭐야?")

        async def go():
            return [
                event
                async for event in ai_chat.stream_ai_chat_turn(
                    db=MagicMock(), req=req, gemini_client=gemini, now=NOW
                )
            ]

        with (
            patch.object(ai_chat, "understand_question", understand),
            patch.object(ai_chat, "_execute_tool", execute),
            patch.object(ai_chat, "record_ai_usage", return_value=0.0),
            patch.object(ai_chat, "build_public_cache_key", return_value=(None, 0)),
            patch.object(ai_chat, "get_cached_ai_response", return_value=None),
        ):
            events = asyncio.run(go())

        self.assertEqual(len(gemini.calls), 2)
        self.assertEqual(execute.await_count, 2)
        self.assertTrue(any(name == "card" for name, _ in events))
        self.assertTrue(any(name == "clarification" for name, _ in events))
        self.assertIn("15:00에 출발해 15:33에 도착해요", events[-1][1]["text"])

    def test_unclear_conversations_skip_decision(self) -> None:
        just_asked = [AiHistoryMessage(role="user", text="셔틀")]
        for request in ({"history": just_asked}, {"recent_context": "셔틀 18:30"}, {"message": "셔틀 언제야\n(천안역)"}):
            with self.subTest(request=request):
                _, mocks = self.run_turn(self.SHUTTLE, self.FOUND, turn("확인했어요."), **request)
                mocks.understand.assert_not_awaited()
                self.assertEqual(len(mocks.gemini.calls), 1)


if __name__ == "__main__":
    unittest.main()
