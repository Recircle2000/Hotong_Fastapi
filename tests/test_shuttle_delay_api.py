import fnmatch
import os
import sys
import tempfile
import types
import unittest
import uuid
from datetime import date, datetime, time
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

    def test_two_waiting_reports_confirm_delay(self):
        first = self.report()
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(body["matched_schedule_id"], 1)
        self.assertFalse(body["item"]["confirmed"])
        self.assertIn("server_time", body)

        self.assertEqual(self.report().status_code, 200)
        delays = self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()
        self.assertTrue(delays["enabled"])
        [item] = delays["items"]
        self.assertEqual(item["schedule_id"], 1)
        self.assertEqual(item["status"], "delayed")
        self.assertEqual(item["delay_minutes"], 8)
        self.assertTrue(item["confirmed"])
        self.assertEqual(item["reporter_count"], 2)

    def test_report_invalidates_cached_delays(self):
        self.report()
        self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()})
        self.assertIn(f"shuttle_delays:{TODAY.isoformat()}", self.redis.store)
        self.report()
        self.assertNotIn(f"shuttle_delays:{TODAY.isoformat()}", self.redis.store)

    def test_not_yet_stops_survive_serialization_and_cache(self):
        response = self.report(report_type="NOT_YET")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [(stop["stop_order"], stop["count"]) for stop in response.json()["item"]["not_yet"]["stops"]],
            [(2, 1)],
        )
        # 처음은 계산 결과, 두 번째는 캐시에서 읽은 결과
        for _ in range(2):
            delays = self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()
            [item] = delays["items"]
            [stop] = item["not_yet"]["stops"]
            self.assertEqual(stop["stop_order"], 2)
            self.assertEqual(stop["count"], 1)
            self.assertFalse(stop["skip_possible"])
            self.assertIsNotNone(stop["as_of"])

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
        self.now = kst("08:55")
        response = self.report(device=device, report_type="NOT_YET")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "ALREADY_REPORTED")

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
        [item] = self.client.get("/shuttle/delays", params={"date": TODAY.isoformat()}).json()["items"]
        self.assertEqual(item["reporter_count"], 1)
        self.assertFalse(item["confirmed"])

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
        self.assertEqual(response.json()["matched_schedule_id"], 1)
        self.assertEqual(response.json()["item"]["status"], "skipped")
        self.assertEqual(
            response.json()["item"]["skipped_stops"], [{"stop_order": 3, "count": 1, "confirmed": False}]
        )


if __name__ == "__main__":
    unittest.main()
