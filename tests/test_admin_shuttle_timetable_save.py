import os
import tempfile
import unittest
from datetime import date, time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.middleware.sessions import SessionMiddleware

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)

from database import get_db
from models import Base, User
from models.schedule_types import ScheduleType
from models.shuttle import Schedule, ScheduleStop, ShuttleRoute, ShuttleStation
from models.shuttle_delay import ShuttleRunOverride
from routers import admin_v2, admin_v2_shuttle_timetable
from utils.security import hash_password

URL = "/api/admin-v2/shuttle-timetable/Weekday/routes/1"


class AdminShuttleTimetableSaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        cls.engine = create_engine(
            f"sqlite:///{cls.db_path}",
            connect_args={"check_same_thread": False},
        )
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(bind=cls.engine)

        cls.app = FastAPI()
        cls.app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
        cls.app.include_router(admin_v2.router)
        cls.app.include_router(admin_v2_shuttle_timetable.router)

        def override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        cls.app.dependency_overrides[get_db] = override_get_db

    @classmethod
    def tearDownClass(cls):
        Base.metadata.drop_all(bind=cls.engine)
        cls.engine.dispose()
        os.close(cls.db_fd)
        os.unlink(cls.db_path)

    def setUp(self):
        with self.SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                db.execute(table.delete())

            db.add(
                User(
                    email="admin@example.com",
                    hashed_password=hash_password("secret123"),
                    is_admin=True,
                )
            )
            db.add(ScheduleType(id=1, schedule_type="Weekday", schedule_type_name="평일", is_activate=True))
            db.add_all(
                [
                    ShuttleRoute(id=1, route_name="KTX 순환", direction="UP"),
                    ShuttleRoute(id=2, route_name="온양방향", direction="UP"),
                ]
            )
            db.add_all(
                [
                    ShuttleStation(id=1, name="출발", latitude=36.0, longitude=127.0, is_active=True),
                    ShuttleStation(id=2, name="천안아산역", latitude=36.1, longitude=127.1, is_active=True),
                    ShuttleStation(id=3, name="도착", latitude=36.2, longitude=127.2, is_active=True),
                ]
            )
            db.flush()
            db.add_all(
                [
                    Schedule(id=10, route_id=1, schedule_type="Weekday", start_time=time(8, 0), end_time=time(8, 30)),
                    Schedule(id=11, route_id=1, schedule_type="Weekday", start_time=time(9, 10), end_time=time(9, 30)),
                    Schedule(id=30, route_id=2, schedule_type="Weekday", start_time=time(10, 0), end_time=time(10, 30)),
                ]
            )
            db.flush()
            db.add_all(
                [
                    # 예전 데이터처럼 stop_order가 1, 2, 4로 띄어 있다.
                    ScheduleStop(schedule_id=10, station_id=1, arrival_time=time(8, 0), stop_order=1),
                    ScheduleStop(schedule_id=10, station_id=2, arrival_time=time(8, 10), stop_order=2),
                    ScheduleStop(schedule_id=10, station_id=3, arrival_time=time(8, 30), stop_order=4),
                    ScheduleStop(schedule_id=11, station_id=2, arrival_time=time(9, 10), stop_order=2),
                    ScheduleStop(schedule_id=11, station_id=3, arrival_time=time(9, 30), stop_order=4),
                    ScheduleStop(schedule_id=30, station_id=1, arrival_time=time(10, 0), stop_order=1),
                    ScheduleStop(schedule_id=30, station_id=3, arrival_time=time(10, 30), stop_order=2),
                ]
            )
            db.add(ShuttleRunOverride(schedule_id=10, service_date=date(2026, 12, 1), status="CANCELLED"))
            db.commit()

        self.client = TestClient(self.app)

    def login(self):
        response = self.client.post(
            "/api/admin-v2/auth/login",
            json={"email": "admin@example.com", "password": "secret123"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)

    def current_payload(self):
        return {
            "station_ids": [1, 2, 3],
            "base_schedule_ids": [10, 11],
            "rows": [
                {"schedule_id": 10, "times": ["08:00", "08:10", "08:30"]},
                {"schedule_id": 11, "times": [None, "09:10", "09:30"]},
            ],
        }

    def stops(self, schedule_id):
        with self.SessionLocal() as db:
            return [
                (stop.station_id, stop.arrival_time.strftime("%H:%M"), stop.stop_order)
                for stop in db.query(ScheduleStop)
                .filter(ScheduleStop.schedule_id == schedule_id)
                .order_by(ScheduleStop.stop_order)
            ]

    def schedules(self, route_id=1):
        with self.SessionLocal() as db:
            return {
                schedule.id: (schedule.start_time.strftime("%H:%M"), schedule.end_time.strftime("%H:%M"))
                for schedule in db.query(Schedule).filter(Schedule.route_id == route_id)
            }

    def test_requires_admin_session(self):
        response = self.client.put(URL, json=self.current_payload())

        self.assertEqual(response.status_code, 401)

    def test_saving_unchanged_table_touches_nothing(self):
        self.login()

        response = self.client.put(URL, json=self.current_payload())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["unchanged_count"], 2)
        self.assertEqual(response.json()["updated_count"], 0)
        # 띄어 있던 stop_order도 그대로 남는다.
        self.assertEqual(self.stops(10), [(1, "08:00", 1), (2, "08:10", 2), (3, "08:30", 4)])

    def test_edit_cell_delete_row_add_row_and_drop_column(self):
        self.login()
        payload = {
            "station_ids": [2, 3],
            "base_schedule_ids": [10, 11],
            "rows": [
                {"schedule_id": 10, "times": ["08:15", "08:30"]},
                {"schedule_id": None, "times": ["12:00", "12:20"]},
            ],
        }

        response = self.client.put(URL, json=payload)

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(
            (result["created_count"], result["updated_count"], result["deleted_count"], result["unchanged_count"]),
            (1, 1, 1, 0),
        )
        schedules = self.schedules()
        self.assertNotIn(11, schedules)
        self.assertEqual(schedules[10], ("08:15", "08:30"))
        self.assertEqual(self.stops(10), [(2, "08:15", 1), (3, "08:30", 2)])
        new_id = next(schedule_id for schedule_id in schedules if schedule_id not in (10, 11))
        self.assertEqual(schedules[new_id], ("12:00", "12:20"))
        self.assertEqual(self.stops(new_id), [(2, "12:00", 1), (3, "12:20", 2)])
        self.assertEqual(self.stops(11), [])

        with self.SessionLocal() as db:
            # 회차 ID가 유지돼서 지연 제보의 운행 상태 기록이 남는다.
            self.assertEqual(db.query(ShuttleRunOverride).filter_by(schedule_id=10).count(), 1)
        # 다른 노선은 건드리지 않는다.
        self.assertEqual(self.schedules(route_id=2), {30: ("10:00", "10:30")})

    def test_empty_rows_delete_every_schedule_of_route(self):
        self.login()

        response = self.client.put(
            URL, json={"station_ids": [1, 2, 3], "base_schedule_ids": [10, 11], "rows": []}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted_count"], 2)
        self.assertEqual(self.schedules(), {})

    def test_stale_base_ids_are_rejected(self):
        self.login()
        payload = self.current_payload()
        payload["base_schedule_ids"] = [10]
        payload["rows"] = payload["rows"][:1]

        response = self.client.put(URL, json=payload)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "STALE_TIMETABLE")
        self.assertEqual(set(self.schedules()), {10, 11})

    def assert_rejected(self, payload, status_code, code):
        response = self.client.put(URL, json=payload)
        self.assertEqual(response.status_code, status_code, response.text)
        self.assertEqual(response.json()["detail"]["code"], code)
        self.assertEqual(self.stops(10), [(1, "08:00", 1), (2, "08:10", 2), (3, "08:30", 4)])
        self.assertEqual(set(self.schedules()), {10, 11})

    def test_time_going_backwards_is_rejected(self):
        self.login()
        payload = self.current_payload()
        payload["rows"][0]["times"] = ["08:00", "07:10", "08:30"]

        self.assert_rejected(payload, 400, "TIME_ORDER")

    def test_row_without_times_is_rejected(self):
        self.login()
        payload = self.current_payload()
        payload["rows"][1]["times"] = [None, None, None]

        self.assert_rejected(payload, 400, "EMPTY_ROW")

    def test_row_length_must_match_columns(self):
        self.login()
        payload = self.current_payload()
        payload["rows"][1]["times"] = ["09:10", "09:30"]

        self.assert_rejected(payload, 400, "INVALID_ROW")

    def test_schedule_of_other_route_is_rejected(self):
        self.login()
        payload = self.current_payload()
        payload["rows"][1]["schedule_id"] = 30

        self.assert_rejected(payload, 400, "SCHEDULE_MISMATCH")

    def test_duplicate_station_and_unknown_station_are_rejected(self):
        self.login()
        payload = self.current_payload()
        payload["station_ids"] = [1, 2, 2]
        self.assert_rejected(payload, 400, "DUPLICATE_STATION")

        payload["station_ids"] = [1, 2, 99]
        self.assert_rejected(payload, 404, "STATION_NOT_FOUND")

    def test_schedule_that_does_not_fit_table_is_rejected(self):
        """순환 회차(같은 정류장 두 번)나 열과 순서가 다른 회차는 저장하면 데이터가 바뀌므로 막는다."""
        with self.SessionLocal() as db:
            # 회차 11을 도착 → 천안아산역 순서로 바꾼다(열 순서와 반대).
            for stop in db.query(ScheduleStop).filter(ScheduleStop.schedule_id == 11):
                stop.stop_order = 1 if stop.station_id == 3 else 2
            db.commit()
        self.login()

        response = self.client.put(URL, json=self.current_payload())

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "UNSUPPORTED_TIMETABLE")
        self.assertEqual(self.stops(10), [(1, "08:00", 1), (2, "08:10", 2), (3, "08:30", 4)])

    def test_loop_schedule_visiting_station_twice_is_rejected(self):
        with self.SessionLocal() as db:
            db.add(ScheduleStop(schedule_id=10, station_id=1, arrival_time=time(8, 50), stop_order=5))
            db.commit()
        self.login()

        response = self.client.put(URL, json=self.current_payload())

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "UNSUPPORTED_TIMETABLE")
        self.assertEqual(len(self.stops(10)), 4)


if __name__ == "__main__":
    unittest.main()
