import fnmatch
import os
import sys
import tempfile
import types
import unittest
import uuid
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)

holidayskr_stub = types.ModuleType("holidayskr")
holidayskr_stub.is_holiday = lambda _date: False
sys.modules["holidayskr"] = holidayskr_stub

from database import get_db
from models import Base, ShuttleDelayReport, ShuttleReportDevice
from models.shuttle import Schedule, ScheduleStop, ShuttleRoute, ShuttleStation
from routers import admin_v2_shuttle_delay, app_config, shuttle
from routers.admin_v2 import get_admin_api_user
from services import shuttle_delay
from services.app_settings import (
    clear_app_settings_cache,
    set_shuttle_delay_enabled,
    set_shuttle_delay_min_reporters,
    set_shuttle_skip_prone_stops,
)


KST = ZoneInfo("Asia/Seoul")
TODAY = date(2026, 11, 9)


def kst(hhmm: str) -> datetime:
    hour, minute = map(int, hhmm.split(":"))
    return datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, tzinfo=KST)


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, data, expire=None):
        self.store[key] = data
        return True

    def delete_pattern(self, pattern):
        keys = [key for key in self.store if fnmatch.fnmatchcase(key, pattern)]
        for key in keys:
            del self.store[key]
        return len(keys)


class ShuttleDelayApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        cls.engine = create_engine(f"sqlite:///{cls.db_path}", connect_args={"check_same_thread": False})
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(bind=cls.engine)

        cls.app = FastAPI()
        cls.app.include_router(shuttle.router, prefix="/shuttle")
        cls.app.include_router(app_config.router)
        cls.app.include_router(admin_v2_shuttle_delay.router)

        def override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        cls.app.dependency_overrides[get_db] = override_get_db
        cls.app.dependency_overrides[get_admin_api_user] = lambda: SimpleNamespace(id=1)
        cls.client = TestClient(cls.app)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        os.close(cls.db_fd)
        os.unlink(cls.db_path)

    def setUp(self):
        with self.engine.begin() as conn:
            for table in reversed(Base.metadata.sorted_tables):
                conn.execute(table.delete())
        clear_app_settings_cache()
        shuttle_delay.clear_rate_limits()
        shuttle_delay._local_cache.clear()
        self.redis = FakeRedis()
        self.now = kst("08:48")
        patches = [
            patch("services.shuttle_delay.get_cache", side_effect=self.redis.get),
            patch("services.shuttle_delay.set_cache", side_effect=self.redis.set),
            patch("services.shuttle_delay.delete_pattern", side_effect=self.redis.delete_pattern),
            patch("services.shuttle_delay._resolve_schedule_type", return_value="Weekday"),
            patch("services.shuttle_delay.now_kst", side_effect=lambda: self.now),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        db = self.SessionLocal()
        try:
            db.add(ShuttleRoute(id=1, route_name="아캠 → 천캠", direction="UP"))
            for station_id in (1, 2, 3):
                db.add(ShuttleStation(id=station_id, name=f"정류장{station_id}", latitude=36.7, longitude=127.0))
            # 08:30 회차, 09:30 회차 (정류장 1→2→3, 10분 간격)
            for schedule_id, start in ((1, 8), (2, 9)):
                db.add(
                    Schedule(
                        id=schedule_id,
                        route_id=1,
                        schedule_type="Weekday",
                        start_time=time(start, 30),
                        end_time=time(start, 50),
                    )
                )
                for order, station_id in enumerate((1, 2, 3), start=1):
                    db.add(
                        ScheduleStop(
                            schedule_id=schedule_id,
                            station_id=station_id,
                            stop_order=order,
                            arrival_time=time(start, 30 + (order - 1) * 10),
                        )
                    )
            db.commit()
            set_shuttle_delay_enabled(db, True, admin_id=None)
            set_shuttle_delay_min_reporters(db, 2, admin_id=None)
        finally:
            db.close()

    def report(self, device=None, station_id=2, report_type="ARRIVED", mode="WAITING", ip="203.0.113.1", **extra):
        body = {
            "route_id": 1,
            "station_id": station_id,
            "report_type": report_type,
            "mode": mode,
            "hint_schedule_id": 1,
            "stop_order_hint": station_id,
        }
        body.update(extra)
        headers = {"X-Real-IP": ip}
        if device is not False:
            headers["X-Device-Id"] = device or str(uuid.uuid4())
        return self.client.post("/shuttle/delay-reports", json=body, headers=headers)

    def test_disabled_switch_rejects_and_hides(self):
        db = self.SessionLocal()
        set_shuttle_delay_enabled(db, False, admin_id=None)
        db.close()
        response = self.report()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "SHUTTLE_DELAY_DISABLED")
        delays = self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()
        self.assertFalse(delays["enabled"])
        self.assertFalse(self.client.get("/api/app-config").json()["shuttle_delay_report_enabled"])

    def delays(self):
        return self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()

    def stop_live(self, station_id, route_id=1):
        return next(
            (stop for stop in self.delays()["stops"] if stop["station_id"] == station_id and stop["route_id"] == route_id),
            None,
        )

    def add_route(self, route_id, starts, stations=(1, 2, 3)):
        """route_id 노선에 starts(시, 분) 회차를 더한다. 정류장 사이 10분."""
        db = self.SessionLocal()
        try:
            db.add(ShuttleRoute(id=route_id, route_name=f"노선{route_id}", direction="UP"))
            for index, (hour, minute) in enumerate(starts):
                schedule_id = route_id * 100 + index
                begin = datetime.combine(TODAY, time(hour, minute))
                db.add(
                    Schedule(
                        id=schedule_id,
                        route_id=route_id,
                        schedule_type="Weekday",
                        start_time=begin.time(),
                        end_time=(begin + timedelta(minutes=10 * (len(stations) - 1))).time(),
                    )
                )
                for order, station_id in enumerate(stations, start=1):
                    db.add(
                        ScheduleStop(
                            schedule_id=schedule_id,
                            station_id=station_id,
                            stop_order=order,
                            arrival_time=(begin + timedelta(minutes=10 * (order - 1))).time(),
                        )
                    )
            db.commit()
        finally:
            db.close()

    def test_two_waiting_reports_confirm_delay(self):
        first = self.report()
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(body["route_ids"], [1])
        self.assertEqual(len(body["report_ids"]), 1)
        uuid.UUID(body["client_report_id"])
        self.assertIn("server_time", body)

        self.assertEqual(self.report().status_code, 200)
        delays = self.delays()
        self.assertTrue(delays["enabled"])
        # 앞뒤 회차와 1시간 떨어진 회차라 지연을 그 회차 것으로 보여 준다.
        [item] = delays["items"]
        self.assertEqual(item["schedule_id"], 1)
        self.assertEqual(item["status"], "delayed")
        self.assertEqual(item["delay_minutes"], 8)
        self.assertTrue(item["confirmed"])
        self.assertEqual(item["reporter_count"], 2)
        self.assertNotIn("not_yet", item)
        self.assertNotIn("skipped_stops", item)

        live = self.stop_live(2)
        self.assertEqual(live["last_bus"]["reporters"], 2)
        self.assertEqual(live["last_bus"]["at"], kst("08:48").isoformat())
        self.assertFalse(live["last_bus"]["rider"])
        # 정류장2에서 본 버스가 정류장3에 닿을 예상
        self.assertEqual(self.stop_live(3)["approaching"]["eta"], kst("08:58").isoformat())

    def test_close_runs_hide_run_delay_but_keep_stop_facts(self):
        # 10분 간격 회차: 08:40 회차가 늦은 건지 08:50 회차가 정시인 건지 알 수 없다.
        self.add_route(2, [(8, 20), (8, 30), (8, 40)])
        for _ in range(2):
            self.assertEqual(self.report(route_id=2).status_code, 200)
        delays = self.delays()
        self.assertEqual([item for item in delays["items"] if item["route_id"] == 2], [])
        self.assertEqual(self.stop_live(2, route_id=2)["last_bus"]["reporters"], 2)

    def test_report_invalidates_cached_delays(self):
        self.report()
        self.delays()
        self.assertIn(f"shuttle_delays:v3:{TODAY.isoformat()}", self.redis.store)
        self.report()
        self.assertNotIn(f"shuttle_delays:v3:{TODAY.isoformat()}", self.redis.store)

    def test_local_cache_hit_does_not_extend_expiry(self):
        self.report()
        key = f"shuttle_delays:v3:{TODAY.isoformat()}"
        clock = [1000.0]
        with patch("services.shuttle_delay.time_module.monotonic", side_effect=lambda: clock[0]):
            self.delays()
            expires = shuttle_delay._local_cache[key][1]
            # 만료 전에 계속 폴링해도 만료 시각은 그대로여야 시간이 지나며 바뀌는 상태가 다시 계산된다.
            clock[0] += shuttle_delay.LOCAL_CACHE_TTL_SECONDS - 1
            self.delays()
            self.assertEqual(shuttle_delay._local_cache[key][1], expires)
            clock[0] += 2
            self.delays()
            self.assertGreater(shuttle_delay._local_cache[key][1], expires)

    def test_local_cache_drops_expired_dates(self):
        clock = [1000.0]
        with patch("services.shuttle_delay.time_module.monotonic", side_effect=lambda: clock[0]):
            for offset in range(5):
                self.client.get("/shuttle/delays", params={"date": (TODAY + timedelta(days=offset + 1)).isoformat()})
            clock[0] += shuttle_delay.LOCAL_CACHE_TTL_SECONDS + 1
            self.delays()
        self.assertEqual(list(shuttle_delay._local_cache), [f"shuttle_delays:v3:{TODAY.isoformat()}"])

    def test_not_yet_since_survives_serialization_and_cache(self):
        response = self.report(report_type="NOT_YET", waited_minutes=10)
        self.assertEqual(response.status_code, 200, response.text)
        # 처음은 계산 결과, 두 번째는 캐시에서 읽은 결과
        for _ in range(2):
            live = self.stop_live(2)
            self.assertEqual(live["not_yet"]["since"], kst("08:38").isoformat())
            self.assertEqual(live["not_yet"]["count"], 1)
            self.assertEqual(live["not_yet"]["as_of"], kst("08:48").isoformat())
            self.assertIsNone(live["last_bus"])
            self.assertFalse(live["skip_possible"])

    def test_not_yet_to_several_routes_saves_only_routes_running_now(self):
        self.add_route(2, [(8, 35)])
        self.add_route(3, [(12, 0)])
        response = self.report(route_ids=[1, 2, 3], report_type="NOT_YET", waited_minutes=5)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["route_ids"], [1, 2])
        self.assertEqual(len(body["report_ids"]), 2)
        self.assertIsNotNone(self.stop_live(2, route_id=2)["not_yet"])

        self.now = kst("12:40")
        response = self.report(route_ids=[1, 2], report_type="NOT_YET")
        self.assertEqual(response.json()["detail"]["code"], "NO_RUN_NEARBY")

    def test_bus_sightings_take_only_one_route(self):
        self.add_route(2, [(8, 35)])
        response = self.report(route_ids=[1, 2])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "INVALID_REPORT")

    def test_invalid_combinations_are_rejected(self):
        cases = [
            {"report_type": "ARRIVED", "waited_minutes": 5},
            {"report_type": "NOT_YET", "waited_minutes": 61},
            {"report_type": "NOT_YET", "full": True},
            {"report_type": "ARRIVED", "mode": "RIDING", "full": True},
        ]
        for case in cases:
            with self.subTest(case=case):
                response = self.report(**case)
                self.assertIn(response.status_code, (400, 422), response.text)

    def test_full_bus_counts_as_arrival(self):
        self.assertEqual(self.report(full=True).status_code, 200)
        self.assertTrue(self.stop_live(2)["last_bus"]["full"])

    def test_elapsed_seconds_moves_observed_time(self):
        # 08:48에 받았지만 5분 전에 누른 제보는 08:43에 본 것이다.
        response = self.report(elapsed_seconds=300)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.stop_live(2)["last_bus"]["at"], kst("08:43").isoformat())

        # 10:00에 받은 NOT_YET은 09:30 회차 정류장1의 시간 창(20분) 밖이지만,
        # 10분 전(09:50)에 누른 것이면 안이다.
        self.now = kst("10:00")
        self.assertEqual(self.report(station_id=1, report_type="NOT_YET").status_code, 400)
        self.assertEqual(
            self.report(station_id=1, report_type="NOT_YET", elapsed_seconds=600).status_code, 200
        )
        self.assertEqual(self.report(elapsed_seconds=601).json()["detail"]["code"], "REPORT_TOO_OLD")

    def test_retry_with_same_client_id_is_saved_once(self):
        device = str(uuid.uuid4())
        client_id = str(uuid.uuid4())
        first = self.report(device=device, client_report_id=client_id)
        self.assertEqual(first.status_code, 200, first.text)
        # 응답을 못 받아 여러 번 보내도 같은 결과이고, 레이트 리밋에 세지 않는다.
        for _ in range(10):
            again = self.report(device=device, client_report_id=client_id)
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(again.json()["report_ids"], first.json()["report_ids"])
        db = self.SessionLocal()
        try:
            self.assertEqual(db.query(ShuttleDelayReport).count(), 1)
        finally:
            db.close()

    def test_withdraw_within_two_minutes(self):
        device = str(uuid.uuid4())
        client_id = str(uuid.uuid4())
        self.add_route(2, [(8, 35)])
        self.assertEqual(
            self.report(device=device, client_report_id=client_id, route_ids=[1, 2], report_type="NOT_YET").status_code,
            200,
        )
        self.assertIsNotNone(self.stop_live(2))

        other = self.client.delete(f"/shuttle/delay-reports/{client_id}", headers={"X-Device-Id": str(uuid.uuid4())})
        self.assertEqual(other.status_code, 404)

        self.now = kst("08:49")
        response = self.client.delete(f"/shuttle/delay-reports/{client_id}", headers={"X-Device-Id": device})
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(self.delays()["stops"], [])
        db = self.SessionLocal()
        try:
            self.assertEqual(db.query(ShuttleDelayReport).count(), 0)
        finally:
            db.close()

    def test_withdraw_after_undo_window_is_rejected(self):
        device = str(uuid.uuid4())
        client_id = str(uuid.uuid4())
        self.assertEqual(self.report(device=device, client_report_id=client_id).status_code, 200)
        self.now = kst("08:51")
        response = self.client.delete(f"/shuttle/delay-reports/{client_id}", headers={"X-Device-Id": device})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "UNDO_EXPIRED")

    def test_arrival_downstream_clears_not_yet_and_approaching(self):
        self.now = kst("08:52")
        self.assertEqual(self.report(station_id=3, report_type="NOT_YET", waited_minutes=5).status_code, 200)
        self.assertEqual(self.report(station_id=2, mode="RIDING").status_code, 200)
        live = self.stop_live(3)
        self.assertEqual(live["approaching"]["from_station_id"], 2)
        self.assertTrue(live["approaching"]["rider"])
        self.assertEqual(live["approaching"]["eta"], kst("09:02").isoformat())
        self.assertEqual(live["not_yet"]["since"], kst("08:47").isoformat())

        self.now = kst("09:00")
        self.assertEqual(self.report(station_id=3).status_code, 200)
        live = self.stop_live(3)
        self.assertIsNone(live["approaching"])
        self.assertIsNone(live["not_yet"])
        self.assertEqual(live["last_bus"]["at"], kst("09:00").isoformat())

    def test_upstream_not_yet_and_passed_estimate(self):
        self.now = kst("08:52")
        self.assertEqual(self.report(station_id=2, report_type="NOT_YET", waited_minutes=5).status_code, 200)
        upstream = self.stop_live(3)["upstream_not_yet"]
        self.assertEqual(upstream["station_id"], 2)
        self.assertEqual(upstream["since"], kst("08:47").isoformat())
        self.assertEqual(upstream["travel_minutes"], 10)
        self.assertIsNone(self.stop_live(3)["approaching"])

        # 뒤 정류장 탑승자 제보로 정류장2를 08:50쯤 지난 것으로 본다.
        self.now = kst("09:00")
        self.assertEqual(self.report(station_id=3, mode="RIDING").status_code, 200)
        live = self.stop_live(2)
        self.assertEqual(live["passed_estimate"]["at"], kst("08:50").isoformat())
        self.assertEqual(live["passed_estimate"]["from_station_id"], 3)
        self.assertTrue(live["passed_estimate"]["rider"])
        # 08:52 "안 와요"는 그 뒤에 낸 것이라 남지만, 구간은 지나간 것으로 보이는 08:50부터로 잘린다.
        self.assertEqual(live["not_yet"]["since"], kst("08:50").isoformat())

    def test_station_not_on_route_and_no_run_nearby(self):
        db = self.SessionLocal()
        db.add(ShuttleStation(id=9, name="다른 정류장", latitude=36.7, longitude=127.0))
        db.commit()
        db.close()
        response = self.report(station_id=9)
        self.assertEqual(response.json()["detail"]["code"], "STATION_NOT_ON_ROUTE")

        self.now = kst("12:00")
        response = self.report()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "NO_RUN_NEARBY")

    def test_waiting_passed_by_is_rejected(self):
        response = self.report(report_type="PASSED_BY", mode="WAITING")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "INVALID_REPORT")

    def test_riding_not_yet_is_rejected(self):
        # 버스 안에서 "아직 출발 안 했어요"를 받으면 운행 중인 회차가 결행 의심으로 잡힌다.
        response = self.report(report_type="NOT_YET", mode="RIDING")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "INVALID_REPORT")

    def test_delays_list_skip_prone_stops(self):
        db = self.SessionLocal()
        try:
            set_shuttle_skip_prone_stops(
                db,
                [
                    {"route_id": 1, "station_id": 3, "start": "07:30", "end": "09:30"},
                    {"route_id": 1, "station_id": "bad"},
                ],
                admin_id=None,
            )
        finally:
            db.close()
        delays = self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()
        self.assertEqual(
            delays["skip_prone_stops"],
            [{"route_id": 1, "station_id": 3, "start": "07:30", "end": "09:30"}],
        )

    def test_duplicate_report_conflicts(self):
        device = str(uuid.uuid4())
        self.assertEqual(self.report(device=device, report_type="NOT_YET").status_code, 200)
        self.now = kst("08:52")
        response = self.report(device=device, report_type="NOT_YET")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "ALREADY_REPORTED")
        # 5분이 지나면 더 기다린 사람이 다시 알릴 수 있다.
        self.now = kst("08:54")
        self.assertEqual(self.report(device=device, report_type="NOT_YET", waited_minutes=10).status_code, 200)

    def test_missing_or_invalid_device_id(self):
        self.assertEqual(self.report(device=False).status_code, 400)
        self.assertEqual(self.report(device="not-a-uuid").json()["detail"]["code"], "DEVICE_ID_INVALID")

    def test_device_rate_limit(self):
        device = str(uuid.uuid4())
        codes = []
        for minute in range(8):
            self.now = kst(f"08:{40 + minute}")
            codes.append(self.report(device=device, station_id=1 + minute % 3).status_code)
        self.assertIn(429, codes)

    def test_rate_limit_keys_are_capped(self):
        with patch.object(shuttle_delay, "_MAX_TRACKED_KEYS", 3):
            for index in range(10):
                self.assertTrue(shuttle_delay._hit(f"device:{index}", 6, 1000.0 + index))
            self.assertEqual(list(shuttle_delay._rate_buckets), ["device:7", "device:8", "device:9"])
            # 다시 쓴 키는 뒤로 가서 가장 나중에 버려진다.
            shuttle_delay._hit("device:7", 6, 1100.0)
            shuttle_delay._hit("device:new", 6, 1101.0)
            self.assertEqual(list(shuttle_delay._rate_buckets), ["device:9", "device:7", "device:new"])

    def test_shared_ip_is_not_limited_like_a_device(self):
        codes = [self.report(ip="198.51.100.1").status_code for _ in range(20)]
        self.assertTrue(all(code == 200 for code in codes), codes)

    def test_blocked_device_is_rejected_and_its_reports_ignored(self):
        device = str(uuid.uuid4())
        self.report(device=device)
        self.report()
        db = self.SessionLocal()
        device_row = db.query(ShuttleReportDevice).order_by(ShuttleReportDevice.id).first()
        db.close()
        response = self.client.post(f"/api/admin-v2/shuttle-delays/devices/{device_row.id}/block", json={})
        self.assertEqual(response.status_code, 204)

        self.now = kst("08:52")
        self.assertEqual(self.report(device=device, station_id=3).status_code, 403)
        [item] = self.delays()["items"]
        self.assertEqual(item["reporter_count"], 1)
        self.assertFalse(item["confirmed"])
        # 차단한 기기가 정류장3에서 본 버스는 빠지고, 다른 기기가 정류장2에서 본 버스만 다가온다.
        live = self.stop_live(3)
        self.assertIsNone(live["last_bus"])
        self.assertEqual(live["approaching"]["reporters"], 1)

    def test_admin_hide_report_removes_it_from_aggregation(self):
        self.report()
        self.report()
        listing = self.client.get(
            "/api/admin-v2/shuttle-delays/reports", params={"date": TODAY.isoformat()}
        ).json()
        self.assertEqual(len(listing["items"]), 2)
        self.assertEqual(listing["items"][0]["matched_schedule_id"], 1)
        self.assertEqual(listing["items"][0]["matched_start_time"], "08:30")
        report_id = listing["items"][0]["id"]

        response = self.client.patch(f"/api/admin-v2/shuttle-delays/reports/{report_id}", json={"is_hidden": True})
        self.assertEqual(response.status_code, 204)
        [item] = self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()["items"]
        self.assertEqual(item["reporter_count"], 1)

    def test_admin_override_cancelled_including_future_date(self):
        future = date(2026, 11, 10)
        response = self.client.put(
            "/api/admin-v2/shuttle-delays/runs/2/override",
            json={"date": future.isoformat(), "status": "CANCELLED", "note": "운휴 공지"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        run = next(item for item in response.json() if item["schedule_id"] == 2)
        self.assertEqual(run["override_status"], "CANCELLED")
        self.assertEqual(run["status"], "cancelled")

        delays = self.client.get("/shuttle/delays", params={"date": future.isoformat()}).json()
        self.assertEqual([(item["schedule_id"], item["status"]) for item in delays["items"]], [(2, "cancelled")])

        response = self.client.put(
            "/api/admin-v2/shuttle-delays/runs/2/override", json={"date": future.isoformat(), "status": None}
        )
        self.assertIsNone(next(item for item in response.json() if item["schedule_id"] == 2)["override_status"])

    def test_rider_skip_notice_is_returned(self):
        self.now = kst("08:38")
        response = self.report(station_id=3, report_type="PASSED_BY", mode="RIDING")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.delays()["items"], [])
        live = self.stop_live(3)
        self.assertEqual(live["skipped"], {"at": kst("08:38").isoformat(), "count": 1})

    def test_admin_list_shows_waited_minutes_and_full(self):
        self.report(report_type="NOT_YET", waited_minutes=10)
        self.report(full=True)
        listing = self.client.get(
            "/api/admin-v2/shuttle-delays/reports", params={"date": TODAY.isoformat()}
        ).json()["items"]
        values = sorted((item["report_type"], item["waited_minutes"], item["is_full"]) for item in listing)
        self.assertEqual(values, [("ARRIVED", None, True), ("NOT_YET", 10, False)])


if __name__ == "__main__":
    unittest.main()
