import asyncio
import logging
import math
import os
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)

from database import get_db  # noqa: E402
from models import AppSetting, Base  # noqa: E402
from routers import app_config, weather  # noqa: E402
from services import weather_kma as kma  # noqa: E402
from services import weather_store as store  # noqa: E402
from services.app_settings import clear_app_settings_cache, set_weather_enabled  # noqa: E402
from services.weather_message import MESSAGE_MAX_LENGTH, HomeWeather, build_home_message  # noqa: E402
from services.weather_view import (  # noqa: E402
    build_current_view,
    build_forecast_view,
    is_daytime,
    summarize_condition,
)
from utils import redis_client  # noqa: E402

KST = kma.KST
SECRET = "abc%2Bsecret%3D%3D"


def kst(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=KST)


class FakeKma:
    """활용가이드 형식대로 답하는 가짜 기상청. 발표 시각에 맞는 범위의 값만 준다."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.fail: set[str] = set()  # 오류를 낼 기능 이름
        self.missing: set[tuple[str, str]] = set()  # 자료가 아직 없는 (기능, 발표 시각)
        self.rain_hours: set[str] = set()  # "2026-12-19T15" 꼴
        self.observed_precipitation = "0"
        self.dry_probability = "10"

    def count(self, operation: str) -> int:
        return sum(1 for name, _ in self.calls if name == operation)

    def __call__(self, url, timeout=None):
        parts = urlsplit(url)
        operation = parts.path.rsplit("/", 1)[-1]
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        issued = query.get("tmFc") or query["base_date"] + query["base_time"]
        page = int(query["pageNo"])
        if page == 1:
            self.calls.append((operation, issued))
        request = httpx.Request("GET", url)
        if operation in self.fail:
            raise httpx.ConnectTimeout(f"timeout {url}", request=request)
        if (operation, issued) in self.missing:
            return httpx.Response(
                200, request=request, json={"response": {"header": {"resultCode": "03", "resultMsg": "NO_DATA"}}}
            )
        items = getattr(self, operation)(datetime.strptime(issued, "%Y%m%d%H%M"))
        size = int(query["numOfRows"])
        body = {"items": {"item": items[(page - 1) * size: page * size]}, "totalCount": len(items)}
        return httpx.Response(
            200, request=request, json={"response": {"header": {"resultCode": "00"}, "body": body}}
        )

    def getUltraSrtNcst(self, issue):
        values = {"T1H": "5.6", "REH": "45", "WSD": "2.1", "PTY": self.observed_precipitation, "RN1": "0"}
        return [{"category": name, "obsrValue": value} for name, value in values.items()]

    def _rain(self, at):
        return f"{at:%Y-%m-%dT%H}" in self.rain_hours

    @staticmethod
    def _rows(at, values):
        return [
            {"fcstDate": f"{at:%Y%m%d}", "fcstTime": f"{at:%H%M}", "category": name, "fcstValue": value}
            for name, value in values.items()
        ]

    def getUltraSrtFcst(self, issue):
        rows = []
        for offset in range(1, 7):
            at = issue.replace(minute=0) + timedelta(hours=offset)
            rain = self._rain(at)
            # 강수확률을 일부러 빼 단기예보로 채워지는지 본다. 기온 20은 초단기예보라는 표시다.
            rows += self._rows(at, {
                "T1H": "20", "SKY": "4", "PTY": "1" if rain else "0", "RN1": "1mm 미만" if rain else "강수없음",
                "REH": "50", "WSD": "3.4",
            })
        return rows

    def getVilageFcst(self, issue):
        rows = []
        coded_from = issue.date() + timedelta(days=4 if issue.hour >= 17 else 3)
        at = issue + timedelta(hours=1)
        while at.date() <= coded_from:
            coded = at.date() == coded_from
            if not coded or at.hour % 3 == 0:
                rain = self._rain(at)
                values = {
                    "TMP": "3", "SKY": "1", "PTY": "1" if rain else "0", "POP": "80" if rain else self.dry_probability,
                    "PCP": ("1" if coded else "6.2mm") if rain else "강수없음",
                    "SNO": "적설없음", "REH": "60", "WSD": "2" if coded else "1.5",
                }
                # 활용가이드의 발표 시각별 최저·최고기온 표: 오늘 최저는 02시, 오늘 최고는 11시 발표까지
                if at.hour == 6:
                    values["TMN"] = "-4.0"
                if at.hour == 15 and (at.date() != issue.date() or issue.hour <= 11):
                    values["TMX"] = "7.0"
                rows += self._rows(at, values)
            at += timedelta(hours=1)
        return rows

    def getMidLandFcst(self, issue):
        item = {"regId": "11C20000", "rnSt4Am": 0, "rnSt4Pm": 0, "wf4Am": "", "wf4Pm": ""}
        for day in (5, 6, 7):
            item |= {f"wf{day}Am": "흐리고 비/눈", f"wf{day}Pm": "구름많음", f"rnSt{day}Am": 60, f"rnSt{day}Pm": 20}
        for day in (8, 9, 10):
            item |= {f"wf{day}": "맑음", f"rnSt{day}": 10}
        return [item]

    def getMidTa(self, issue):
        item = {"regId": "11C20302", "taMin4": 0, "taMax4": 0}
        for day in range(5, 11):
            item |= {f"taMin{day}": -day, f"taMax{day}": day}
        return [item]


class WeatherTestCase(unittest.TestCase):
    """Redis가 꺼진 상태에서 가짜 기상청으로 동기화한다."""

    def setUp(self):
        store.reset_state()
        self.kma = FakeKma()
        for patcher in (
            patch("services.weather_kma.httpx.get", self.kma),
            patch.dict(os.environ, {"API_KEY": SECRET}),
            patch("utils.redis_client.REDIS_ENABLED", False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(store.reset_state)
        logging.getLogger("services.weather_store").setLevel(logging.CRITICAL)
        self.addCleanup(logging.getLogger("services.weather_store").setLevel, logging.NOTSET)

    def sync(self, text: str) -> datetime:
        now = kst(text)
        self.assertTrue(store.sync_weather(now))
        return now

    def current(self, now, campus="asan"):
        return build_current_view(store.get_state(), campus, now)

    def forecast(self, now, campus="asan"):
        return build_forecast_view(store.get_state(), campus, now)


class IssueTimeTests(unittest.TestCase):
    def check(self, product, now, expected):
        self.assertEqual(kma.latest_issue(product, kst(now)), kst(expected), (product, now))

    def test_waits_until_api_provides_the_issue(self):
        self.check(kma.OBSERVATION, "2026-12-19T10:11", "2026-12-19T09:00")
        self.check(kma.OBSERVATION, "2026-12-19T10:12", "2026-12-19T10:00")
        self.check(kma.ULTRA, "2026-12-19T10:46", "2026-12-19T09:30")
        self.check(kma.ULTRA, "2026-12-19T10:47", "2026-12-19T10:30")
        self.check(kma.SHORT, "2026-12-19T05:11", "2026-12-19T02:00")
        self.check(kma.SHORT, "2026-12-19T05:12", "2026-12-19T05:00")

    def test_around_midnight(self):
        self.check(kma.OBSERVATION, "2026-12-20T00:05", "2026-12-19T23:00")
        self.check(kma.OBSERVATION, "2026-12-20T00:12", "2026-12-20T00:00")
        self.check(kma.ULTRA, "2026-12-20T00:20", "2026-12-19T23:30")
        self.check(kma.ULTRA, "2026-12-19T23:50", "2026-12-19T23:30")
        self.check(kma.SHORT, "2026-12-19T23:12", "2026-12-19T23:00")
        self.check(kma.SHORT, "2027-01-01T02:11", "2026-12-31T23:00")

    def test_mid_term_is_issued_once_a_day_at_18(self):
        self.check(kma.MID_LAND, "2026-12-19T06:30", "2026-12-18T18:00")
        self.check(kma.MID_LAND, "2026-12-19T18:12", "2026-12-19T18:00")

    def test_previous_and_next_issue(self):
        self.assertEqual(kma.previous_issue(kma.SHORT, kst("2026-12-20T02:00")), kst("2026-12-19T23:00"))
        self.assertEqual(kma.previous_issue(kma.ULTRA, kst("2026-12-20T00:30")), kst("2026-12-19T23:30"))
        self.assertEqual(
            kma.next_issue_available_at(kma.SHORT, kst("2026-12-19T23:30")), kst("2026-12-20T02:12")
        )

    def test_other_time_zones_are_converted_to_kst(self):
        now = datetime.fromisoformat("2026-12-19T15:30:00+00:00")  # KST 20일 00:30
        self.assertEqual(kma.latest_issue(kma.OBSERVATION, now), kst("2026-12-20T00:00"))


def to_grid(latitude, longitude):
    """활용가이드의 위경도 → 격자 변환 예제 프로그램을 옮긴 것."""
    degree = math.pi / 180
    radius = 6371.00877 / 5.0
    first, second, origin_lon, origin_lat = 30 * degree, 60 * degree, 126 * degree, 38 * degree

    def tangent(value):
        return math.tan(math.pi * 0.25 + value * 0.5)

    sn = math.log(math.cos(first) / math.cos(second)) / math.log(tangent(second) / tangent(first))
    sf = tangent(first) ** sn * math.cos(first) / sn
    origin = radius * sf / tangent(origin_lat) ** sn
    distance = radius * sf / tangent(latitude * degree) ** sn
    theta = (longitude * degree - origin_lon) * sn
    return (
        int(distance * math.sin(theta) + 210 / 5 + 1.5),
        int(origin - distance * math.cos(theta) + 675 / 5 + 1.5),
    )


class GridTests(unittest.TestCase):
    def test_campus_grid_matches_official_conversion(self):
        self.assertEqual(to_grid(37.488201, 126.929810), (59, 125))  # 활용가이드 예제
        for campus in kma.CAMPUSES.values():
            self.assertEqual(to_grid(campus.latitude, campus.longitude), (campus.nx, campus.ny), campus.code)


class ParseTests(unittest.TestCase):
    def test_amounts(self):
        cases = {
            ("강수없음", "mm"): (0.0, None),
            ("적설없음", "cm"): (0.0, None),
            ("-", "mm"): (0.0, None),
            ("0", "mm"): (0.0, None),
            ("1mm 미만", "mm"): (0.1, "1mm 미만"),
            ("0.5cm 미만", "cm"): (0.1, "0.5cm 미만"),
            ("6.2mm", "mm"): (6.2, "6.2mm"),
            ("30.0~50.0mm", "mm"): (30.0, "30~50mm"),
            ("50.0mm 이상", "mm"): (50.0, "50mm 이상"),
            ("50.0mm이상", "mm"): (50.0, "50mm 이상"),
            ("5.0cm 이상", "cm"): (5.0, "5cm 이상"),
            # 연장 기간의 정성정보 코드(1 약한 비)를 1mm로 읽으면 안 된다.
            ("1", "mm"): (None, None),
            ("3", "mm"): (None, None),
            (None, "mm"): (None, None),
            ("", "mm"): (None, None),
            ("-999", "mm"): (None, None),
            ("999mm", "mm"): (None, None),
        }
        for (value, unit), expected in cases.items():
            self.assertEqual(kma.parse_amount(value, unit), expected, value)

    def test_missing_numbers_are_null(self):
        for value in (None, "", "-999", "999", "900", "-900", "abc", "nan"):
            self.assertIsNone(kma.parse_number(value), value)
        self.assertEqual(kma.parse_number("-3.5"), -3.5)

    def test_codes_become_conditions(self):
        self.assertEqual([kma.parse_sky(code) for code in "134"], ["clear", "partly_cloudy", "cloudy"])
        self.assertIsNone(kma.parse_sky("9"))
        self.assertEqual(
            [kma.parse_precipitation_type(code) for code in range(8)],
            ["none", "rain", "sleet", "snow", "shower", "rain", "sleet", "snow"],
        )
        self.assertIsNone(kma.parse_precipitation_type("-999"))

    def test_mid_term_phrases(self):
        for phrase, expected in {
            "맑음": "clear", "구름많음": "partly_cloudy", "흐림": "cloudy", "구름많고 비": "rain",
            "흐리고 눈": "snow", "흐리고 비/눈": "sleet", "흐리고 소나기": "shower", "": None, "안개": None,
        }.items():
            self.assertEqual(kma.parse_mid_condition(phrase), expected, phrase)

    def test_half_day_summary(self):
        def slots(*pairs):
            return [{"precipitation_type": kind, "sky": sky} for kind, sky in pairs]

        self.assertEqual(summarize_condition(slots(("none", "clear"), ("rain", "cloudy"))), "rain")
        self.assertEqual(summarize_condition(slots(("rain", None), ("snow", None))), "sleet")
        self.assertEqual(summarize_condition(slots(("none", "clear"), ("none", "cloudy"))), "cloudy")
        self.assertIsNone(summarize_condition([]))


class RequestTests(WeatherTestCase):
    def test_key_is_sent_as_is_and_never_leaks(self):
        seen = []

        def failing(url, timeout=None):
            seen.append(url)
            raise httpx.ConnectTimeout(f"timeout {url}", request=httpx.Request("GET", url))

        with patch("services.weather_kma.httpx.get", failing), self.assertRaises(kma.WeatherFetchError) as caught:
            kma.fetch(kma.OBSERVATION, "asan", kst("2026-12-19T10:00"))
        self.assertIn(f"ServiceKey={SECRET}", seen[0])  # 다시 인코딩하면 %252B가 된다
        self.assertNotIn("secret", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_httpx_info_log_hides_the_key(self):
        client_logger = logging.getLogger("httpx")
        with self.assertLogs(client_logger, level="INFO") as logs:
            client_logger.info("HTTP Request: %s %s", "GET", httpx.URL(f"https://apis.data.go.kr/a?ServiceKey={SECRET}&b=1"))
        self.assertNotIn("secret", logs.output[0])
        self.assertIn("b=1", logs.output[0])

    def test_gateway_error_is_reported_by_code_only(self):
        payload = {"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"returnAuthMsg": SECRET, "returnReasonCode": "31"}}}
        answer = httpx.Response(401, json=payload, request=httpx.Request("GET", "https://example.test"))
        with patch("services.weather_kma.httpx.get", return_value=answer):
            with self.assertRaises(kma.WeatherFetchError) as caught:
                kma.fetch(kma.SHORT, "asan", kst("2026-12-19T02:00"))
        self.assertIn("활용기간 만료", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_long_responses_are_read_page_by_page(self):
        with patch("services.weather_kma.ROWS_PER_PAGE", 300):
            paged = kma.fetch(kma.SHORT, "asan", kst("2026-12-19T23:00"))
        self.assertEqual(paged, kma.fetch(kma.SHORT, "asan", kst("2026-12-19T23:00")))


class SyncTests(WeatherTestCase):
    def test_only_new_issues_are_fetched(self):
        self.sync("2026-12-19T02:50")
        first = len(self.kma.calls)
        # 두 캠퍼스의 실황·초단기·단기·중기기온과, 함께 쓰는 중기육상 한 번
        self.assertEqual(first, 9)
        self.sync("2026-12-19T03:05")
        self.assertEqual(len(self.kma.calls), first)
        self.sync("2026-12-19T03:12")
        self.assertEqual(self.kma.calls[first:], [("getUltraSrtNcst", "202612190300")] * 2)

    def test_sleeps_until_the_next_issue_or_retry(self):
        now = self.sync("2026-12-19T02:50")
        self.assertEqual(store.seconds_until_next_sync(store.get_state(), now), 22 * 60)  # 03:12 실황
        self.kma.fail.add("getUltraSrtNcst")
        now = self.sync("2026-12-19T03:12")
        self.assertEqual(store.seconds_until_next_sync(store.get_state(), now), 3 * 60)

    def test_retries_are_limited_per_issue(self):
        self.sync("2026-12-19T02:50")
        self.kma.fail.add("getUltraSrtNcst")
        before = self.kma.count("getUltraSrtNcst")
        for minute in range(12, 60):
            store.sync_weather(kst(f"2026-12-19T03:{minute}"))
        tries = (self.kma.count("getUltraSrtNcst") - before) / len(kma.CAMPUSES)
        self.assertEqual(tries, len(store.RETRY_DELAYS_MINUTES[kma.OBSERVATION]) + 1)
        self.kma.fail.clear()
        now = self.sync("2026-12-19T04:12")  # 다음 발표분은 다시 받는다
        self.assertEqual(self.current(now)["observed_at"], kst("2026-12-19T04:00"))

    def test_mid_term_retries_last_until_the_next_issue(self):
        self.kma.fail.add("getMidLandFcst")
        now = kst("2026-12-19T18:12")
        while now < kst("2026-12-20T14:00"):
            store.sync_weather(now)
            now += timedelta(minutes=5)
        self.assertLessEqual(self.kma.count("getMidLandFcst"), len(store.RETRY_DELAYS_MINUTES[kma.MID_LAND]) + 1)
        self.kma.fail.clear()  # 다음 날 오후에 활용신청이 승인된 경우
        for minutes in range(0, 250, 5):
            store.sync_weather(now + timedelta(minutes=minutes))
        entry = store.get_state()["data"][store.entry_key(kma.MID_LAND, kma.MID_LAND_REGION)]
        self.assertEqual(entry["issued_at"], "2026-12-19T18:00:00+09:00")

    def test_shutdown_skips_the_remaining_jobs(self):
        started, release, calls = threading.Event(), threading.Event(), []

        def slow_fetch(product, target, issue):
            calls.append((product, target))
            started.set()
            release.wait(5)
            raise kma.WeatherFetchError("느린 응답")

        async def run_and_stop():
            task = asyncio.create_task(store.weather_sync_loop())
            await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            release.set()

        self.addCleanup(store._stopping.clear)
        with patch.object(store, "SYNC_START_DELAY_SECONDS", 0), patch("services.weather_kma.fetch", slow_fetch):
            asyncio.run(run_and_stop())  # 작업 스레드가 끝날 때까지 기다린다
        self.assertEqual(len(calls), 1)

    def test_falls_back_to_previous_issue_when_latest_is_not_ready(self):
        self.kma.missing.add(("getVilageFcst", "202612190500"))
        now = self.sync("2026-12-19T05:12")
        self.assertEqual(self.forecast(now)["short_term_issued_at"], kst("2026-12-19T02:00"))
        self.kma.missing.clear()
        now = self.sync("2026-12-19T05:15")
        self.assertEqual(self.forecast(now)["short_term_issued_at"], kst("2026-12-19T05:00"))

    def test_one_failing_api_keeps_its_last_value_and_updates_the_rest(self):
        self.sync("2026-12-19T09:20")
        self.kma.fail |= {"getVilageFcst", "getMidTa"}
        now = self.sync("2026-12-19T11:20")
        forecast = self.forecast(now)
        self.assertEqual(forecast["observed_at"], kst("2026-12-19T11:00"))
        self.assertEqual(forecast["short_term_issued_at"], kst("2026-12-19T08:00"))
        self.assertTrue(forecast["available"])
        self.assertFalse(forecast["is_stale"])
        self.assertEqual(len(forecast["daily"]), 7)

    def test_unexpected_errors_do_not_stop_other_apis(self):
        with patch("services.weather_kma.fetch_ultra", side_effect=RuntimeError(SECRET)):
            with self.assertLogs("services.weather_store", level="WARNING") as logs:
                now = self.sync("2026-12-19T09:50")
        self.assertNotIn("secret", "".join(logs.output))
        self.assertTrue(self.current(now)["available"])

    def test_today_extremes_survive_later_issues(self):
        self.sync("2026-12-19T02:20")
        before = self.kma.count("getVilageFcst")
        now = None
        for hour in (5, 8, 11, 14, 17, 20, 23):
            now = self.sync(f"2026-12-19T{hour:02}:20")
        today = self.forecast(now)["daily"][0]
        self.assertEqual((today["min_temperature"], today["max_temperature"]), (-4, 7))
        self.assertEqual(self.kma.count("getVilageFcst") - before, 7 * 2)  # 다시 받은 이전 발표분이 없다

    def test_today_extremes_are_refetched_after_restart(self):
        now = self.sync("2026-12-19T20:20")
        self.assertIn(("getVilageFcst", "202612190200"), self.kma.calls)
        today = self.forecast(now)["daily"][0]
        self.assertEqual((today["min_temperature"], today["max_temperature"]), (-4, 7))
        self.assertEqual(today["am_condition"], "clear")  # 지나간 오전도 채워진다
        self.assertEqual(self.forecast(now)["short_term_issued_at"], kst("2026-12-19T20:00"))

    def test_refetch_uses_the_day_before_when_0200_is_gone(self):
        self.kma.missing.add(("getVilageFcst", "202612190200"))
        now = self.sync("2026-12-19T20:20")
        self.assertIn(("getVilageFcst", "202612182300"), self.kma.calls)
        self.assertEqual(self.forecast(now)["daily"][0]["min_temperature"], -4)

    def test_just_after_midnight_yesterdays_issue_has_todays_extremes(self):
        now = self.sync("2026-12-20T00:15")
        self.assertNotIn(("getVilageFcst", "202612200200"), self.kma.calls)
        today = self.forecast(now)["daily"][0]
        self.assertEqual(today["date"], date(2026, 12, 20))
        self.assertEqual((today["min_temperature"], today["max_temperature"]), (-4, 7))


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    def eval(self, script, count, key, token):
        if self.values.get(key) == token:
            del self.values[key]
            return 1
        return 0


class SharedStateTests(WeatherTestCase):
    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        for patcher in (
            patch("utils.redis_client.REDIS_ENABLED", True),
            patch("utils.redis_client.redis_client", self.redis),
            patch("utils.redis_client._redis_down_until", 0.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_another_process_reads_redis_instead_of_calling(self):
        now = self.sync("2026-12-19T09:50")
        calls = len(self.kma.calls)
        store.reset_state()  # 메모리가 빈 다른 프로세스
        self.sync("2026-12-19T09:50")
        self.assertEqual(len(self.kma.calls), calls)
        self.assertTrue(self.current(now)["available"])
        self.assertNotIn(store.LOCK_KEY, self.redis.values)

    def test_locked_process_does_not_call(self):
        self.redis.values[store.LOCK_KEY] = "other"
        self.assertFalse(store.sync_weather(kst("2026-12-19T09:50")))
        self.assertEqual(self.kma.calls, [])
        self.assertEqual(self.redis.values[store.LOCK_KEY], "other")  # 남의 잠금은 풀지 않는다

    def test_retry_count_is_shared(self):
        self.kma.fail.add("getUltraSrtNcst")
        self.sync("2026-12-19T09:50")
        calls = len(self.kma.calls)
        store.reset_state()
        self.sync("2026-12-19T09:51")
        self.assertEqual(len(self.kma.calls), calls)

    def test_memory_is_used_when_redis_goes_down_or_is_behind(self):
        now = self.sync("2026-12-19T09:50")
        behind = self.redis.values[store.STATE_CACHE_KEY]
        self.sync("2026-12-19T10:20")
        self.redis.values[store.STATE_CACHE_KEY] = behind
        self.assertEqual(
            build_current_view(store.get_state(force_reload=True), "asan", now)["observed_at"],
            kst("2026-12-19T10:00"),
        )
        self.redis.get = MagicMock(side_effect=redis_client.redis.exceptions.ConnectionError("down"))
        with patch("builtins.print"):
            self.assertTrue(store.get_state(force_reload=True)["data"])


class ForecastTests(WeatherTestCase):
    def test_hourly_covers_48_hours_and_prefers_ultra(self):
        now = self.sync("2026-12-19T09:50")
        hourly = self.forecast(now)["hourly"]
        # 재시작 직후에도 지금 시각(09시)은 다시 받은 02시 발표분으로 채워진다.
        self.assertEqual([hour["time"] for hour in hourly], [
            kst("2026-12-19T09:00") + timedelta(hours=offset) for offset in range(48)
        ])
        by_time = {hour["time"]: hour for hour in hourly}
        near, far = by_time[kst("2026-12-19T15:00")], by_time[kst("2026-12-19T16:00")]
        self.assertEqual((near["temperature"], near["condition"]), (20, "cloudy"))
        self.assertEqual(near["precipitation_probability"], 10)  # 초단기예보에 없어 단기예보로 채움
        self.assertEqual((far["temperature"], far["condition"]), (3, "clear"))
        self.assertEqual((near["precipitation_type"], near["precipitation_amount"]), ("none", 0.0))

    def test_amount_text_follows_the_chosen_forecast(self):
        self.kma.rain_hours = {"2026-12-19T15", "2026-12-19T16"}
        now = self.sync("2026-12-19T09:50")
        by_time = {hour["time"].hour: hour for hour in self.forecast(now)["hourly"][:12]}
        self.assertEqual((by_time[15]["precipitation_amount"], by_time[15]["precipitation_amount_text"]), (0.1, "1mm 미만"))
        self.assertEqual((by_time[16]["precipitation_amount"], by_time[16]["precipitation_amount_text"]), (6.2, "6.2mm"))

    def test_extended_day_codes_are_not_read_as_values(self):
        self.kma.rain_hours = {"2026-12-22T12"}
        slots = kma.fetch(kma.SHORT, "asan", kst("2026-12-19T08:00"))["slots"]
        slot = slots["2026-12-22T12:00:00+09:00"]
        self.assertEqual(slot["precipitation_type"], "rain")
        self.assertIsNone(slot["precipitation_amount"])
        self.assertIsNone(slot["wind_speed"])

    def test_seven_days_have_no_gap_or_overlap_at_any_hour(self):
        for start in ("2026-12-19T00:20", "2026-12-19T02:20", "2026-12-19T12:00", "2026-12-19T17:20", "2026-12-19T18:20", "2026-12-19T23:50"):
            with self.subTest(start):
                store.reset_state()
                now = self.sync(start)
                daily = self.forecast(now)["daily"]
                self.assertEqual([day["date"] for day in daily], [now.date() + timedelta(days=n) for n in range(7)])
                sources = [day["source_type"] for day in daily]
                self.assertEqual(sources, sorted(sources, reverse=True))  # short가 앞, mid가 뒤
                self.assertEqual(set(sources), {"short", "mid"})
                for day in daily:
                    self.assertNotIn("unknown", (day["pm_condition"],))
                    self.assertIsNotNone(day["min_temperature"], day)
                    self.assertIsNotNone(day["max_temperature"], day)

    def test_mid_term_days_use_the_right_offset(self):
        now = self.sync("2026-12-19T12:00")  # 중기는 18일 18시 발표, 단기는 22일까지
        daily = self.forecast(now)["daily"]
        self.assertEqual([day["source_type"] for day in daily], ["short"] * 4 + ["mid"] * 3)
        first = daily[4]  # 23일 = 18일 + 5일
        self.assertEqual(first["date"], date(2026, 12, 23))
        self.assertEqual((first["min_temperature"], first["max_temperature"]), (-5, 5))
        self.assertEqual((first["am_condition"], first["pm_condition"]), ("sleet", "partly_cloudy"))
        self.assertEqual((first["am_precipitation_probability"], first["pm_precipitation_probability"]), (60, 20))

    def test_new_mid_issue_does_not_open_a_gap_when_short_term_is_late(self):
        self.sync("2026-12-19T14:20")
        self.kma.fail.add("getVilageFcst")  # 17시 단기예보를 못 받으면 23일은 이전 중기예보에만 있다
        now = self.sync("2026-12-19T18:20")
        daily = self.forecast(now)["daily"]
        self.assertEqual(self.forecast(now)["mid_term_issued_at"], kst("2026-12-19T18:00"))
        self.assertEqual(daily[4]["source_type"], "mid")
        self.assertEqual(daily[4]["am_condition"], "sleet")

    def test_missing_mid_term_leaves_nulls_not_zeros(self):
        self.kma.fail |= {"getMidLandFcst", "getMidTa"}
        now = self.sync("2026-12-19T12:00")
        last = self.forecast(now)["daily"][6]
        self.assertEqual(last["date"], date(2026, 12, 25))
        self.assertIsNone(last["source_type"])
        self.assertIsNone(last["min_temperature"])
        self.assertIsNone(last["am_precipitation_probability"])
        self.assertEqual(last["am_condition"], "unknown")

    def test_day_and_night(self):
        campus = kma.CAMPUSES["asan"]
        # 12월 19일 아산의 일출은 7시 40분쯤, 일몰은 17시 17분쯤이다.
        for clock, expected in (("07:20", False), ("08:00", True), ("17:00", True), ("17:40", False), ("00:00", False)):
            self.assertEqual(is_daytime(campus, kst(f"2026-12-19T{clock}")), expected, clock)
        self.assertTrue(is_daytime(campus, kst("2026-06-21T19:30")))
        self.assertFalse(is_daytime(campus, kst("2026-06-21T20:15")))


class CurrentTests(WeatherTestCase):
    def test_rain_later_today(self):
        self.kma.rain_hours = {"2026-12-19T15"}
        now = self.sync("2026-12-19T10:20")
        view = self.current(now)
        self.assertEqual(view["message"], "15시부터 비 · 우산을 챙기세요")
        self.assertEqual(view["precipitation"], {
            "is_now": False, "type": "rain", "starts_at": kst("2026-12-19T15:00"), "probability": 80,
        })
        self.assertEqual((view["temperature"], view["condition"], view["is_day"]), (6, "cloudy", True))
        self.assertEqual(view["message_basis"]["kind"], "precipitation_later")

    def test_observed_rain_wins(self):
        self.kma.rain_hours = {"2026-12-19T15"}
        self.kma.observed_precipitation = "1"
        view = self.current(self.sync("2026-12-19T10:20"))
        self.assertEqual(view["message"], "비 · 우산을 챙기세요")
        self.assertEqual(view["condition"], "rain")
        self.assertTrue(view["precipitation"]["is_now"])
        self.assertIsNone(view["precipitation"]["starts_at"])

    def test_rain_tomorrow_is_not_todays_news(self):
        self.kma.rain_hours = {"2026-12-20T00"}
        view = self.current(self.sync("2026-12-19T10:20"))
        self.assertEqual(view["message"], "흐림 · 오늘 비 소식 없음")
        self.assertTrue(view["message_basis"]["rest_of_today_dry"])

    def test_does_not_promise_dry_day_without_enough_forecast(self):
        self.kma.fail.add("getVilageFcst")  # 초단기예보만으로는 저녁까지 알 수 없다
        view = self.current(self.sync("2026-12-19T10:20"))
        self.assertEqual(view["message"], "흐림")
        self.assertIsNone(view["message_basis"]["rest_of_today_dry"])

    def test_high_probability_is_not_called_dry(self):
        now = kst("2026-12-19T10:20")
        for probability, message, dry in (("30", "흐림 · 오늘 비 소식 없음", True), ("40", "흐림", None)):
            store.reset_state()
            self.kma.dry_probability = probability
            store.sync_weather(now)
            view = self.current(now)
            self.assertEqual((view["message"], view["message_basis"]["rest_of_today_dry"]), (message, dry))

    def test_stale_forecast_is_not_called_dry(self):
        self.sync("2026-12-19T08:20")
        self.kma.fail.add("getVilageFcst")
        fresh = self.current(self.sync("2026-12-19T15:00"))
        self.assertTrue(fresh["message_basis"]["rest_of_today_dry"])
        stale = self.current(self.sync("2026-12-19T15:20"))
        self.assertEqual((stale["is_stale"], stale["message"]), (True, "흐림"))
        self.assertIsNone(stale["message_basis"]["rest_of_today_dry"])

    def test_staleness(self):
        self.sync("2026-12-19T10:20")  # 10시 실황, 08시 단기예보
        self.assertFalse(self.current(kst("2026-12-19T12:00"))["is_stale"])
        stale = self.current(kst("2026-12-19T12:30"))
        self.assertTrue(stale["is_stale"])
        self.assertTrue(stale["available"])
        expired = self.current(kst("2026-12-19T13:01"))
        self.assertEqual((expired["is_stale"], expired["available"]), (True, False))
        self.assertNotIn("temperature", expired)
        # 단기예보는 하루까지 쓰되, 지금 날씨는 비운다.
        forecast = self.forecast(kst("2026-12-19T16:00"))
        self.assertEqual((forecast["is_stale"], forecast["available"]), (True, True))
        self.assertIsNone(forecast["current"])
        self.assertFalse(self.forecast(kst("2026-12-20T08:01"))["available"])


class MessageTests(unittest.TestCase):
    NOON = kst("2026-12-19T12:00")

    def message(self, **values):
        values = {"now": self.NOON, "condition": "clear", "rest_of_today_dry": True, **values}
        return build_home_message(HomeWeather(**values))

    def test_priority(self):
        everything = {
            "current_precipitation": "snow", "upcoming_precipitation": "rain", "upcoming_at": kst("2026-12-19T15:00"),
            "temperature": -15.0, "rest_of_today_dry": False,
        }
        self.assertEqual(self.message(**everything).text, "눈 · 길이 미끄러울 수 있어요")
        everything["current_precipitation"] = None
        self.assertEqual(self.message(**everything).text, "15시부터 비 · 우산을 챙기세요")
        everything["upcoming_precipitation"] = None
        self.assertEqual(self.message(**everything).kind, "cold")
        everything["temperature"] = 5.0
        self.assertEqual(self.message(**everything).text, "맑음")
        everything["rest_of_today_dry"] = True
        self.assertEqual(self.message(**everything).text, "맑음 · 오늘 비 소식 없음")

    def test_extreme_temperatures_use_forecast_only_until_it_has_passed(self):
        morning, evening = kst("2026-08-01T08:00"), kst("2026-08-01T19:00")
        hot = self.message(now=morning, temperature=27.0, today_max=34.0)
        self.assertEqual((hot.kind, hot.temperature), ("heat", 34.0))
        self.assertEqual(self.message(now=evening, temperature=28.0, today_max=34.0).kind, "condition")
        self.assertEqual(self.message(now=kst("2026-01-10T06:00"), temperature=-9.0, today_min=-13.0).kind, "cold")
        self.assertEqual(self.message(temperature=-5.0, today_min=-13.0).kind, "condition")
        self.assertEqual(self.message(temperature=32.9).kind, "condition")

    def test_unknown_values(self):
        self.assertIsNone(self.message(condition="unknown", rest_of_today_dry=None).text)
        self.assertEqual(self.message(condition="unknown").text, "오늘 비 소식 없음")
        self.assertNotIn("소식 없음", self.message(rest_of_today_dry=None).text)

    def test_every_message_fits_one_line_without_temperature_or_bus_talk(self):
        late = kst("2026-12-19T23:00")
        kinds = ("rain", "sleet", "snow", "shower")
        messages = [self.message(current_precipitation=kind) for kind in kinds]
        messages += [self.message(upcoming_precipitation=kind, upcoming_at=late) for kind in kinds]
        messages += [self.message(temperature=value) for value in (40.0, -20.0)]
        messages += [self.message(condition=value) for value in ("clear", "partly_cloudy", "cloudy")]
        for message in messages:
            self.assertLessEqual(len(message.text), MESSAGE_MAX_LENGTH, message.text)
            for word in ("℃", "도 ", "버스", "지연"):
                self.assertNotIn(word, message.text)


class WeatherApiTests(WeatherTestCase):
    def setUp(self):
        super().setUp()
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        app = FastAPI()
        app.include_router(weather.router)
        app.include_router(app_config.router)

        def override_get_db():
            with self.SessionLocal() as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)
        clear_app_settings_cache()
        self.now = kst("2026-12-19T10:20")
        patcher = patch("routers.weather._now", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        clear_app_settings_cache()
        self.engine.dispose()
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def enable(self):
        with self.SessionLocal() as db:
            set_weather_enabled(db, True, admin_id=None)

    def test_off_by_default(self):
        store.sync_weather(self.now)
        self.assertIs(self.client.get("/api/app-config").json()["weather_enabled"], False)
        for path in ("current", "forecast"):
            response = self.client.get(f"/weather/{path}", params={"campus": "asan"})
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual((body["enabled"], body["available"]), (False, False))
        self.assertEqual((body["hourly"], body["daily"], body["current"]), ([], [], None))

    def test_no_data_is_not_an_error_and_never_calls_kma(self):
        self.enable()
        for path in ("current", "forecast"):
            response = self.client.get(f"/weather/{path}", params={"campus": "cheonan"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual((response.json()["enabled"], response.json()["available"]), (True, False))
        self.assertEqual(self.kma.calls, [])

    def test_invalid_campus_is_422(self):
        for params in ({"campus": "seoul"}, {}):
            for path in ("current", "forecast"):
                self.assertEqual(self.client.get(f"/weather/{path}", params=params).status_code, 422)

    def test_responses(self):
        self.enable()
        self.assertTrue(self.client.get("/api/app-config").json()["weather_enabled"])
        self.kma.rain_hours = {"2026-12-19T15"}
        store.sync_weather(self.now)
        calls = len(self.kma.calls)
        current = self.client.get("/weather/current", params={"campus": "asan"}).json()
        self.assertEqual(current["observed_at"], "2026-12-19T10:00:00+09:00")
        self.assertEqual(current["updated_at"], "2026-12-19T10:20:00+09:00")
        self.assertEqual(current["precipitation"]["starts_at"], "2026-12-19T15:00:00+09:00")
        self.assertEqual(current["source"], "기상청")
        forecast = self.client.get("/weather/forecast", params={"campus": "asan"}).json()
        self.assertEqual((len(forecast["hourly"]), len(forecast["daily"])), (48, 7))
        self.assertTrue(all(hour["time"].endswith("+09:00") for hour in forecast["hourly"]))
        self.assertEqual(forecast["short_term_issued_at"], "2026-12-19T08:00:00+09:00")
        self.assertEqual(forecast["mid_term_issued_at"], "2026-12-18T18:00:00+09:00")
        self.assertEqual(forecast["current"]["humidity"], 45)
        self.assertEqual(len(self.kma.calls), calls)

    def test_settings_row_is_the_only_database_change(self):
        self.enable()
        with self.SessionLocal() as db:
            self.assertEqual([row.key for row in db.query(AppSetting)], ["weather_enabled"])


class SyncSwitchTests(unittest.TestCase):
    def test_environment_switch(self):
        for value, expected in (("false", False), ("0", False), ("true", True)):
            with patch.dict(os.environ, {"WEATHER_SYNC_ENABLED": value}):
                self.assertEqual(store.weather_sync_enabled(), expected)


if __name__ == "__main__":
    unittest.main()
