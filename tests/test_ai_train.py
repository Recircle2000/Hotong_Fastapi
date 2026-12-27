import asyncio
import re
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx

from services import ai_train, train_timetable
from services.ai_tools import ToolExecutionResult
from services.train_timetable import Train, TrainDataError

KST = ZoneInfo("Asia/Seoul")
STATIONS = {
    name: f"ID-{name}"
    for name in (
        "서울", "용산", "부산", "대전", "광주송정", "광주", "천안아산", "천안", "아산", "온양온천", "익산", "여수EXPO",
        "판교(경기)", "판교(충남)",
    )
}
MONDAY = date(2026, 12, 28)


def at(hm: str, day: date = MONDAY) -> datetime:
    hour, minute = map(int, hm.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)


def train(number: int, grade: str, origin: str, destination: str, dep: str, arr: str, *, day=MONDAY, late=False) -> Train:
    shift = timedelta(days=1 if late else 0)
    return Train(number, grade, origin, destination, at(dep, day) + shift, at(arr, day) + shift)


DAY_TRAINS = [
    train(136, "KTX", "천안아산", "서울", "06:25", "07:09"),
    train(40, "KTX", "천안아산", "서울", "16:07", "16:45"),
    # 용산과 서울에 다 서는 열차
    train(452, "KTX-산천(B-type)", "천안아산", "서울", "17:00", "17:50"),
    train(452, "KTX-산천(B-type)", "천안아산", "용산", "17:00", "17:42"),
    # 이어 붙여 다니는 열차
    train(524, "KTX-산천", "천안아산", "서울", "18:12", "18:56"),
    train(224, "KTX-산천", "천안아산", "서울", "18:12", "18:56"),
    train(60, "KTX", "천안아산", "서울", "19:30", "20:10"),
    train(84, "KTX", "천안아산", "서울", "00:04", "00:42", late=True),
    train(1172, "무궁화호", "천안", "서울", "06:25", "07:40"),
    train(1280, "무궁화호", "천안", "용산", "17:09", "18:23"),
    train(2552, "새마을호", "천안", "용산", "18:21", "19:27"),
    train(1282, "무궁화호", "천안", "용산", "18:40", "19:50"),
]


class TestAiTrain(unittest.TestCase):
    def setUp(self) -> None:
        self.requested: list[tuple[list, list]] = []

    def ask(self, message: str | None = None, *, now: datetime = at("16:30"), trains=DAY_TRAINS, history="", earlier=(), **args):
        if message is None:
            message = f"{args.get('trainType', '')} 기차"

        async def load_stations():
            return STATIONS

        async def load_trains(pairs, days):
            self.requested.append((pairs, days))
            moved = [
                Train(t.number, t.grade, t.origin, t.destination, t.departure + gap, t.arrival + gap)
                for day in days
                for gap in [day - MONDAY]
                for t in trains
            ]
            return [t for t in moved if (t.origin, t.destination) in pairs]

        with (
            patch.object(train_timetable, "load_stations", load_stations),
            patch.object(train_timetable, "load_trains", load_trains),
        ):
            return asyncio.run(ai_train.run_get_train(args=args, user_message=message, now=now, history=history, earlier=earlier))

    @staticmethod
    def lines(result) -> list[str]:
        return [line for line in result.facts.split("\n") if re.match(r"\d\d:\d\d→", line)]

    def test_next_trains_from_both_stations(self) -> None:
        result = self.ask(destination="서울", trainType="전체", pick="next")
        self.assertEqual(
            {k: v for k, v in result.card.items() if k != "stations"},
            {
                "type": "train", "trainType": "전체", "dateLabel": "오늘 · 12월 28일(월)",
                "destinations": ["서울", "용산"], "intent": "next",
            },
        )
        ktx, local = result.card["stations"]
        self.assertEqual((ktx["station"], local["station"]), ("천안아산", "천안"))
        self.assertEqual(
            ktx["trains"][0],
            {
                "departureTime": "17:00", "arrivalTime": "17:42", "destination": "용산", "kind": "KTX",
                "isTourist": False, "minutesLeft": 30, "laterStops": [{"station": "서울", "arrivalTime": "17:50"}],
            },
        )
        self.assertEqual([(t["kind"], t["isTourist"]) for t in local["trains"]][1], ("서해금빛열차", True))
        self.assertEqual(
            result.fallback_text,
            "천안아산역 다음 열차는 17:00 출발(17:42 용산 도착, 17:50 서울 도착, KTX)이에요.\n"
            "천안역 다음 열차는 17:09 출발(18:23 용산 도착, 무궁화호)이에요.",
        )
        self.assertEqual(
            self.lines(result),
            [
                "17:00→17:42 용산, 17:50 서울 KTX 30분 남음",
                "18:12→18:56 서울 KTX 102분 남음",
                "19:30→20:10 서울 KTX 180분 남음",
                "17:09→18:23 용산 무궁화호 39분 남음",
                "18:21→19:27 용산 서해금빛열차(관광열차) 111분 남음",
                "18:40→19:50 용산 무궁화호 130분 남음",
            ],
        )
        # 요금과 열차 번호는 코레일 앱에서 확인하게 한다.
        self.assertNotRegex(result.facts, r"\d번|\d원")
        self.assertIn("코레일 앱", result.facts)
        self.assertIn("막차 00:04", result.facts)

    def test_only_the_asked_station_is_shown(self) -> None:
        for station, arrival in (("서울", "17:50"), ("용산", "17:42")):
            result = self.ask(destination=f"{station}역", trainType="KTX")
            self.assertEqual(self.lines(result)[0], f"17:00→{arrival} {station} KTX 30분 남음")
            self.assertNotIn("laterStops", result.card["stations"][0]["trains"][0])

    def test_named_kind_is_not_answered_with_another_kind(self) -> None:
        def lines(message, **args):
            result = self.ask(message, destination="용산", now=at("05:00"), **args)
            return [line.split()[-3] for line in self.lines(result)], result

        self.assertEqual(lines("용산 가는 무궁화호", trainType="일반열차")[0], ["무궁화호"] * 2)
        with_itx = [*DAY_TRAINS, train(1051, "ITX-새마을", "천안", "용산", "07:00", "08:00")]
        self.assertEqual(lines("용산 가는 새마을호", trainType="일반열차", trains=with_itx)[0], ["ITX-새마을"])
        self.assertEqual(lines("KTX나 무궁화호", trainType="전체")[0], ["KTX", "무궁화호", "무궁화호"])
        self.assertEqual(len(lines("용산 가는 일반열차", trainType="일반열차")[0]), 3)
        kinds, result = lines("용산 가는 누리로", trainType="일반열차")
        self.assertEqual(len(kinds), 3)
        self.assertIn("누리로 열차는 이 구간에 없어", result.facts)
        self.assertEqual(result.payload["missingKind"], "누리로")

    def test_tourist_train_is_not_the_first_choice(self) -> None:
        # 관광열차가 먼저 와도 일반 열차 3편을 채우고, 첫차·막차로는 고르지 않는다.
        result = self.ask(destination="용산", trainType="일반열차", afterTime="18:00")
        self.assertEqual([line[:5] for line in self.lines(result)], ["18:21", "18:40"])
        only = [t for t in DAY_TRAINS if t.number in (1172, 1280, 2552)]
        last = self.ask(destination="용산", trainType="일반열차", pick="last", trains=only)
        self.assertEqual([line[:5] for line in self.lines(last)], ["17:09"])

    def test_after_midnight_train_is_the_last_one(self) -> None:
        def ktx(now: datetime = at("16:30"), **args) -> list[str]:
            return [line[:5] for line in self.lines(self.ask(destination="서울역", trainType="KTX", now=now, **args))]

        self.assertEqual(ktx(pick="last"), ["00:04"])
        self.assertEqual(ktx(pick="first"), ["06:25"])
        self.assertEqual(ktx(afterTime="19:00"), ["19:30", "00:04"])
        self.assertEqual(ktx(now=at("23:50")), ["00:04"])
        # 자정 직후에는 전날 운행분의 막차가 먼저 나온다.
        dawn = at("00:01", MONDAY + timedelta(days=1))
        self.assertEqual(ktx(now=dawn), ["00:04", "06:25", "16:07"])
        self.assertEqual(self.requested[-1][1], [MONDAY, MONDAY + timedelta(days=1)])
        self.assertEqual(ktx(now=dawn, pick="last"), ["00:04"])
        self.assertEqual(self.requested[-1][1], [MONDAY])

    def test_departed_trains_are_not_shown_today(self) -> None:
        result = self.ask(destination="서울역", trainType="KTX", afterTime="12:00")
        self.assertEqual(self.lines(result)[0][:5], "17:00")
        tomorrow = self.ask(destination="서울역", trainType="KTX", afterTime="12:00", date="2026-12-29")
        self.assertEqual(self.lines(tomorrow)[0][:5], "16:07")
        self.assertIn("2026-12-29(화)", tomorrow.facts)

    def test_arrive_by_shows_latest_departures(self) -> None:
        result = self.ask(destination="서울역", trainType="KTX", arriveBy="19:00")
        self.assertEqual([line[:5] for line in self.lines(result)], ["18:12", "17:00"])
        self.assertEqual(result.card["arriveBy"], "19:00")

    def test_station_names(self) -> None:
        def pairs(**args) -> list:
            self.ask(f"{args.get('origin', '')}에서 가는 {args.get('trainType', '')} 기차", **args)
            return self.requested[-1][0]

        self.assertEqual(pairs(origin="아산캠퍼스", destination="부산"), [("천안아산", "부산"), ("천안", "부산")])
        self.assertEqual(pairs(origin="KTX역", destination="부산역"), [("천안아산", "부산")])
        self.assertEqual(pairs(origin="천안역", destination="부산", trainType="KTX"), [("천안아산", "부산")])
        self.assertEqual(pairs(origin="아산역", destination="익산"), [("천안아산", "익산"), ("아산", "익산")])
        self.assertEqual(pairs(origin="천안아산역", destination="익산", trainType="일반열차"), [("아산", "익산")])
        self.assertEqual(pairs(origin="서울역", destination="천안"), [("서울", "천안")])
        self.assertEqual(pairs(destination="광주", trainType="KTX"), [("천안아산", "광주송정"), ("천안아산", "광주")])
        self.assertEqual(pairs(destination="여수엑스포역", trainType="KTX"), [("천안아산", "여수EXPO")])
        self.assertEqual(len(pairs(destination="판교", trainType="KTX")), 2)
        self.assertIn("기차역 목록에 없음", self.ask(destination="강남역").facts)

    def test_origin_the_user_never_said_is_ignored(self) -> None:
        both = [("천안아산", "부산"), ("천안", "부산")]
        self.ask("부산 가는 기차", origin="천안아산역", destination="부산")
        self.assertEqual(self.requested[-1][0], both)
        self.ask("부산 가는 무궁화", origin="천안아산역", destination="부산", trainType="일반열차")
        self.assertEqual(self.requested[-1][0], [("천안", "부산")])
        self.ask("막차는?", history="천안아산역에서 부산 가는 기차", origin="천안아산역", destination="부산")
        self.assertEqual(self.requested[-1][0], [("천안아산", "부산")])

    def test_train_type_the_user_never_said_is_ignored(self) -> None:
        def kind(message: str, train_type: str, history: str = "") -> str:
            return self.ask(message, history=history, destination="서울", trainType=train_type).card["trainType"]

        self.assertEqual(kind("서울 가는 기차", "KTX"), "전체")
        self.assertEqual(kind("KTX역에서 서울 가는 기차", "KTX"), "전체")
        self.assertEqual(kind("서울 가는 KTX", "KTX"), "KTX")
        self.assertEqual(kind("막차는?", "KTX", history="서울 가는 KTX"), "KTX")
        self.assertEqual(kind("서울 가는 무궁화호", "일반열차"), "일반열차")
        self.assertEqual(kind("서울 가는 기차", "일반열차"), "전체")

    def test_upper_limit_the_user_never_said_does_not_hide_next_train(self) -> None:
        args = {"destination": "서울역", "trainType": "KTX", "afterTime": "17:30", "beforeTime": "18:00"}
        self.assertEqual([line[:5] for line in self.lines(self.ask("5시 반쯤 KTX", **args))], ["18:12", "19:30", "00:04"])
        self.assertIn("조건에 맞는 열차가 없음", self.ask("오후 5시 반부터 오후 6시 전 KTX", **args).facts)

    def test_connecting_shuttle_leaves_time_to_transfer(self) -> None:
        def shuttle(destination: str, *arrivals: str, day: str = "2026-12-28") -> ToolExecutionResult:
            journeys = [{"departureTime": "16:40", "arrivalTime": arrival} for arrival in arrivals]
            card = {"type": "shuttle_journey", "destination": destination, "journeys": journeys}
            return ToolExecutionResult(payload={"date": day}, card=card)

        def ask(ride: ToolExecutionResult, after: str = "16:58", **args):
            return self.ask("셔틀 타고 가면 서울 가는 KTX나 기차", destination="서울", afterTime=after, earlier=[ride], **args)

        # 16:58에 내리면 17:00 열차는 빼고, 내린 역의 열차만 보여 준다.
        result = ask(shuttle("천안아산역", "16:58", "17:58"))
        self.assertEqual([line[:5] for line in self.lines(result)], ["18:12", "19:30", "00:04"])
        self.assertEqual({a for a, _ in self.requested[-1][0]}, {"천안아산"})
        self.assertIn("셔틀이 16:58에 도착", result.facts)
        self.assertEqual((result.card["shuttleArrival"], result.card["transferMinutes"]), ("16:58", 5))
        self.assertNotIn("afterTime", result.card)
        for text in (result.facts, result.fallback_text):
            self.assertIn("늦을 수 있으니", text)
        # 딱 5분이면 탈 수 있다. 모델이 이미 여유를 더했으면 또 더하지 않는다.
        for arrival, after in (("16:55", "16:55"), ("16:50", "17:00")):
            self.assertEqual(self.lines(ask(shuttle("천안아산역", arrival), after))[0][:5], "17:00")
        # 이어 타는 셔틀이 아니면 그대로 찾는다.
        for ride in (
            shuttle("천안캠퍼스", "16:58"), shuttle("천안아산역", "17:30"), shuttle("천안아산역", "16:58", day="2026-12-29")
        ):
            result = ask(ride, trainType="KTX")
            self.assertEqual(self.lines(result)[0][:5], "17:00")
            self.assertNotIn("늦을 수 있으니", result.facts + result.fallback_text)

    def test_asks_where_when_destination_is_missing(self) -> None:
        result = self.ask("KTX 시간표 알려줘", trainType="KTX")
        self.assertEqual(result.clarification["question"], "어디로 가는 열차를 볼까요?")
        self.assertEqual(result.clarification["suggestions"][0]["prompt"], "KTX 시간표 알려줘\n(서울)")
        self.assertIn("어디에서 오는", self.ask(destination="천안아산역").clarification["question"])
        self.assertEqual(self.requested, [])

    def test_no_match_states_why(self) -> None:
        self.assertIn("바로 가는 열차가 없음", self.ask(destination="부산").facts)
        self.assertIsNone(self.ask(destination="부산").card)
        self.assertIn("아직 공개되지 않았을", self.ask(destination="부산", date="2027-03-01").facts)
        early = [t for t in DAY_TRAINS if t.number == 136]
        self.assertIn("모두 출발함. 막차는 06:25", self.ask(destination="서울", trains=early).facts)
        self.assertIn("첫차 06:25", self.ask(destination="서울", trains=early, date="2026-12-29", afterTime="09:00").facts)

    def test_answer_with_unknown_time_is_replaced(self) -> None:
        result = self.ask(destination="서울역", trainType="KTX")
        good = "다음 KTX는 17:00 출발 → 17:50 서울 도착이에요."
        self.assertEqual(ai_train.verify_train_answer(good, [result], []), (good, False, None))
        text, corrected, _ = ai_train.verify_train_answer("오후 5시 30분 KTX를 타세요.", [result], [])
        self.assertTrue(corrected)
        self.assertEqual(text, result.fallback_text)

    def test_answer_with_another_ride_is_checked_against_both(self) -> None:
        train_result = self.ask(destination="서울역", trainType="KTX")
        journey = {"departureTime": "16:35", "arrivalTime": "16:48"}
        card = {"type": "shuttle_journey", "origin": "아산캠퍼스", "destination": "천안아산역", "journeys": [journey]}
        shuttle = ToolExecutionResult(payload={"next": ["16:35 출발→16:48 도착"]}, card=card)
        good = "16:35 셔틀을 타면 17:00 KTX를 탈 수 있어요."
        self.assertEqual(ai_train.verify_train_answer(good, [train_result], [shuttle]), (good, False, None))
        for bad in ("", "16:35 셔틀을 타면 17:20 KTX를 탈 수 있어요."):
            text, corrected, _ = ai_train.verify_train_answer(bad, [train_result], [shuttle])
            self.assertEqual(corrected, bool(bad))
            self.assertIn("다음 셔틀은 16:35 출발", text)
            self.assertIn("17:00 출발(17:50 서울 도착, KTX)", text)

    def test_failure_is_reported_without_guessing(self) -> None:
        async def fail():
            raise TrainDataError("점검")

        with patch.object(train_timetable, "load_stations", fail), self.assertLogs("services.ai_train", "WARNING"):
            result = asyncio.run(ai_train.run_get_train(args={"destination": "서울"}, user_message="", now=at("10:00")))
        self.assertIn("error", result.payload)
        self.assertEqual(result.facts, "")


class TestTrainTimetable(unittest.TestCase):
    ROW = {
        "trainno": "00084", "traingradename": "KTX", "depplandtime": 20261229000400, "arrplandtime": "20261229004200",
        "adultcharge": "12800", "depplacename": "천안아산", "arrplacename": "서울",
    }

    def setUp(self) -> None:
        self.cache: dict = {}
        self.calls = 0
        self.reply = httpx.Response(200, json=self.body({"item": self.ROW}))
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            self.assertEqual(request.url.params["serviceKey"], "비밀+키=")
            return self.reply

        async def load_stations():
            return STATIONS

        for target in (
            patch.dict("os.environ", {"API_KEY": "비밀+키="}),
            patch.object(train_timetable, "get_cache", self.cache.get),
            patch.object(train_timetable, "set_cache", lambda key, data, expire=None: self.cache.update({key: data})),
            patch.object(train_timetable, "load_stations", load_stations),
            patch.object(train_timetable, "_paused_until", 0.0),
            patch.object(
                train_timetable.httpx, "AsyncClient",
                lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
            ),
        ):
            target.start()
            self.addCleanup(target.stop)

    @staticmethod
    def body(items, code: str = "00") -> dict:
        return {"response": {"header": {"resultCode": code}, "body": {"items": items}}}

    @staticmethod
    def load() -> list[Train]:
        return asyncio.run(train_timetable.load_trains([("천안아산", "서울")], [MONDAY]))

    def test_timetable_is_saved_for_a_day(self) -> None:
        for _ in range(2):
            trains = self.load()
            self.assertEqual([(t.number, t.label) for t in trains], [(84, "KTX")])
            self.assertEqual(trains[0].departure, at("00:04", MONDAY + timedelta(days=1)))
        self.assertEqual(self.calls, 1)

    def test_saved_timetable_is_used_when_source_is_down(self) -> None:
        self.load()
        next(iter(self.cache.values()))["savedAt"] -= 2 * 24 * 60 * 60
        self.reply = httpx.Response(500)
        with self.assertLogs("services.train_timetable", "WARNING") as logs:
            self.assertEqual(len(self.load()), 1)
        self.assertEqual(self.calls, 2)
        self.assertNotIn("비밀", str(logs.output))

    def test_source_failure_is_not_asked_again_at_once(self) -> None:
        good, self.reply = self.reply, httpx.Response(500)
        for _ in range(2):
            with self.assertRaises(TrainDataError):
                self.load()
        self.assertEqual(self.calls, 1)
        train_timetable._paused_until -= train_timetable._PAUSE_SECONDS
        self.reply = good
        self.assertEqual(len(self.load()), 1)

    def test_errors_do_not_expose_the_key(self) -> None:
        for reply in (httpx.Response(403), httpx.Response(200, text="<xml/>"), httpx.Response(200, json=self.body({}, "22"))):
            self.reply = reply
            train_timetable._paused_until = 0.0
            with self.assertRaises(TrainDataError) as caught:
                self.load()
            self.assertNotIn("비밀", str(caught.exception))
        self.assertEqual(self.cache, {})

    def test_empty_result_is_checked_again_soon(self) -> None:
        self.reply = httpx.Response(200, json=self.body(""))
        self.assertEqual(self.load(), [])
        self.assertEqual(self.load(), [])
        self.assertEqual(self.calls, 1)
        next(iter(self.cache.values()))["savedAt"] -= 2 * 60 * 60
        self.load()
        self.assertEqual(self.calls, 2)


if __name__ == "__main__":
    unittest.main()
