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
from models.holiday import Holiday
from models.schedule_types import ScheduleException, ScheduleType
from models.shuttle import Schedule, ScheduleStop, ShuttleRoute, ShuttleStation
from routers import admin_v2, admin_v2_shuttle_timetable
from utils.security import hash_password


class AdminShuttleScheduleTypeToolsTests(unittest.TestCase):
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
            db.add_all(
                [
                    ScheduleType(id=1, schedule_type="Weekday", schedule_type_name="평일", is_activate=True),
                    # 금요일 유형은 꺼 두어 금요일에 앱 시간표가 비는 상황을 만든다.
                    ScheduleType(id=2, schedule_type="Weekday_friday", schedule_type_name="금요일", is_activate=False),
                    ScheduleType(id=3, schedule_type="Saturday", schedule_type_name="토요일", is_activate=True),
                    ScheduleType(id=4, schedule_type="Holiday", schedule_type_name="공휴일", is_activate=True),
                    ScheduleType(id=5, schedule_type="Vacation", schedule_type_name="방학", is_activate=True),
                ]
            )
            db.add(ShuttleRoute(id=1, route_name="KTX 순환", direction="UP"))
            db.add_all(
                [
                    ShuttleStation(id=1, name="출발", latitude=36.0, longitude=127.0, is_active=True),
                    ShuttleStation(id=2, name="도착", latitude=36.1, longitude=127.1, is_active=True),
                ]
            )
            db.flush()
            for schedule_id, schedule_type, hour in [(10, "Weekday", 8), (11, "Weekday", 9), (20, "Vacation", 10)]:
                db.add(
                    Schedule(
                        id=schedule_id,
                        route_id=1,
                        schedule_type=schedule_type,
                        start_time=time(hour, 0),
                        end_time=time(hour, 20),
                    )
                )
            db.flush()
            for schedule_id, _, hour in [(10, "Weekday", 8), (11, "Weekday", 9), (20, "Vacation", 10)]:
                db.add_all(
                    [
                        ScheduleStop(schedule_id=schedule_id, station_id=1, arrival_time=time(hour, 0), stop_order=1),
                        ScheduleStop(schedule_id=schedule_id, station_id=2, arrival_time=time(hour, 20), stop_order=2),
                    ]
                )
            # 2027-03-03(수)만 방학 시간표
            db.add(
                ScheduleException(
                    start_date=date(2027, 3, 3),
                    end_date=date(2027, 3, 3),
                    schedule_type="Vacation",
                    reason="개교기념일",
                    is_activate=True,
                    include_weekday=True,
                    include_weekday_friday=True,
                    include_saturday=False,
                    include_sunday=False,
                    include_holiday=False,
                )
            )
            # 2027-03-01(월)은 공휴일
            db.add(Holiday(holiday_date=date(2027, 3, 1), name="삼일절", source="manual", is_active=True))
            db.commit()

        self.client = TestClient(self.app)

    def login(self):
        response = self.client.post(
            "/api/admin-v2/auth/login",
            json={"email": "admin@example.com", "password": "secret123"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)

    def test_endpoints_require_admin_session(self):
        self.assertEqual(self.client.get("/api/admin-v2/shuttle-schedule-types").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/admin-v2/shuttle-schedule-types/Weekday/copy",
                json={"target_schedule_type": "Spring", "target_schedule_type_name": "봄학기"},
            ).status_code,
            401,
        )
        self.assertEqual(self.client.get("/api/admin-v2/shuttle-schedule-calendar").status_code, 401)

    def test_summary_counts_schedules_routes_and_exceptions(self):
        self.login()

        response = self.client.get("/api/admin-v2/shuttle-schedule-types")

        self.assertEqual(response.status_code, 200)
        by_code = {item["schedule_type"]: item for item in response.json()}
        self.assertEqual(list(by_code), ["Weekday", "Weekday_friday", "Saturday", "Holiday", "Vacation"])
        self.assertEqual(by_code["Weekday"]["schedule_count"], 2)
        self.assertEqual(by_code["Weekday"]["route_count"], 1)
        self.assertTrue(by_code["Weekday"]["is_base_type"])
        self.assertEqual(by_code["Saturday"]["schedule_count"], 0)
        self.assertEqual(by_code["Vacation"]["exception_count"], 1)
        self.assertFalse(by_code["Vacation"]["is_base_type"])

    def test_copy_into_new_type_duplicates_schedules_and_stops(self):
        self.login()

        response = self.client.post(
            "/api/admin-v2/shuttle-schedule-types/Weekday/copy",
            json={
                "target_schedule_type": "Spring",
                "target_schedule_type_name": "봄학기",
                "target_is_active": False,
            },
        )

        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["copied_schedule_count"], 2)
        self.assertTrue(response.json()["created_type"])
        with self.SessionLocal() as db:
            created = db.query(ScheduleType).filter_by(schedule_type="Spring").one()
            self.assertEqual(created.schedule_type_name, "봄학기")
            self.assertFalse(created.is_activate)
            copies = db.query(Schedule).filter_by(schedule_type="Spring").order_by(Schedule.start_time).all()
            self.assertEqual([copy.start_time for copy in copies], [time(8, 0), time(9, 0)])
            self.assertNotIn(copies[0].id, (10, 11))
            self.assertEqual(
                [(stop.station_id, stop.arrival_time, stop.stop_order) for stop in sorted(copies[0].stops, key=lambda s: s.stop_order)],
                [(1, time(8, 0), 1), (2, time(8, 20), 2)],
            )
            self.assertEqual(db.query(Schedule).filter_by(schedule_type="Weekday").count(), 2)

    def test_copy_into_existing_empty_type(self):
        self.login()

        response = self.client.post(
            "/api/admin-v2/shuttle-schedule-types/Weekday/copy",
            json={"target_schedule_type": "Saturday"},
        )

        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()["created_type"])
        with self.SessionLocal() as db:
            self.assertEqual(db.query(Schedule).filter_by(schedule_type="Saturday").count(), 2)

    def test_copy_refusals(self):
        self.login()
        cases = [
            ({"target_schedule_type": "Vacation"}, 409, "TARGET_NOT_EMPTY"),
            ({"target_schedule_type": "Spring"}, 400, "TARGET_NAME_REQUIRED"),
            ({"target_schedule_type": "Spring", "target_schedule_type_name": "방학"}, 409, "DUPLICATE_TYPE_NAME"),
            ({"target_schedule_type": "Weekday"}, 400, "SAME_TYPE"),
        ]
        for payload, status_code, code in cases:
            with self.subTest(code=code):
                response = self.client.post("/api/admin-v2/shuttle-schedule-types/Weekday/copy", json=payload)
                self.assertEqual(response.status_code, status_code, response.text)
                self.assertEqual(response.json()["detail"]["code"], code)

        empty = self.client.post(
            "/api/admin-v2/shuttle-schedule-types/Saturday/copy",
            json={"target_schedule_type": "Spring", "target_schedule_type_name": "봄학기"},
        )
        self.assertEqual(empty.status_code, 404)
        self.assertEqual(empty.json()["detail"]["code"], "TIMETABLE_EMPTY")

        bad_code = self.client.post(
            "/api/admin-v2/shuttle-schedule-types/Weekday/copy",
            json={"target_schedule_type": "봄 학기", "target_schedule_type_name": "봄학기"},
        )
        self.assertEqual(bad_code.status_code, 422)

        with self.SessionLocal() as db:
            self.assertEqual(db.query(ScheduleType).filter_by(schedule_type="Spring").count(), 0)
            self.assertEqual(db.query(Schedule).count(), 3)

    def test_calendar_shows_applied_type_and_empty_days(self):
        self.login()

        response = self.client.get("/api/admin-v2/shuttle-schedule-calendar?start=2027-03-01&days=7")

        self.assertEqual(response.status_code, 200)
        days = {item["date"]: item for item in response.json()}
        self.assertEqual(len(days), 7)

        # 월: 공휴일이라 공휴일 유형인데 회차가 없다.
        self.assertTrue(days["2027-03-01"]["is_holiday"])
        self.assertEqual(days["2027-03-01"]["schedule_type"], "Holiday")
        self.assertFalse(days["2027-03-01"]["has_timetable"])
        self.assertIsNotNone(days["2027-03-01"]["problem"])
        # 화: 평일 시간표가 정상으로 나간다.
        self.assertEqual(days["2027-03-02"]["schedule_type"], "Weekday")
        self.assertTrue(days["2027-03-02"]["has_timetable"])
        self.assertIsNone(days["2027-03-02"]["problem"])
        # 수: 예외로 방학 시간표
        self.assertEqual(days["2027-03-03"]["schedule_type"], "Vacation")
        self.assertFalse(days["2027-03-03"]["is_base_type"])
        # 금: 금요일 유형이 꺼져 있어 앱 시간표가 비는 날
        self.assertIsNone(days["2027-03-05"]["schedule_type"])
        self.assertIn("비활성화", days["2027-03-05"]["problem"])

    def test_calendar_rejects_too_many_days(self):
        self.login()

        response = self.client.get("/api/admin-v2/shuttle-schedule-calendar?days=100")

        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
