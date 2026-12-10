import os
import tempfile
import unittest
from datetime import time, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.middleware.sessions import SessionMiddleware

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)

from database import get_db
from models import Base, User
from models.schedule_types import ScheduleException, ScheduleType
from models.shuttle import Schedule, ScheduleStop, ShuttleRoute, ShuttleStation
from models.shuttle_delay import ShuttleRunOverride
from routers import admin_v2, admin_v2_shuttle_timetable
from services.shuttle_timetable_admin import kst_today
from utils.security import hash_password


class AdminShuttleTimetableDeleteTests(unittest.TestCase):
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
        today = kst_today()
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
                    ScheduleType(id=2, schedule_type="Vacation", schedule_type_name="방학", is_activate=True),
                ]
            )
            db.add_all(
                [
                    ShuttleRoute(id=1, route_name="KTX 순환", direction="UP"),
                    ShuttleRoute(id=2, route_name="온양방향", direction="UP"),
                ]
            )
            db.add_all(
                [
                    ShuttleStation(id=1, name="캠퍼스", latitude=36.0, longitude=127.0, is_active=True),
                    ShuttleStation(id=2, name="천안아산역", latitude=36.1, longitude=127.1, is_active=True),
                ]
            )
            db.flush()

            schedules = [
                # (id, route, type, hour)
                (10, 1, "Vacation", 8),
                (11, 1, "Vacation", 9),
                (12, 2, "Vacation", 10),
                (20, 1, "Weekday", 8),
            ]
            for schedule_id, route_id, schedule_type, hour in schedules:
                db.add(
                    Schedule(
                        id=schedule_id,
                        route_id=route_id,
                        schedule_type=schedule_type,
                        start_time=time(hour, 0),
                        end_time=time(hour, 20),
                    )
                )
            db.flush()
            for schedule_id, _, _, hour in schedules:
                db.add_all(
                    [
                        ScheduleStop(schedule_id=schedule_id, station_id=1, arrival_time=time(hour, 0), stop_order=1),
                        ScheduleStop(schedule_id=schedule_id, station_id=2, arrival_time=time(hour, 20), stop_order=2),
                    ]
                )

            all_days = dict(
                include_weekday=True,
                include_weekday_friday=True,
                include_saturday=True,
                include_sunday=True,
                include_holiday=True,
            )
            db.add_all(
                [
                    ScheduleException(
                        start_date=today - timedelta(days=30),
                        end_date=today - timedelta(days=20),
                        schedule_type="Vacation",
                        reason="지난 방학",
                        is_activate=True,
                        **all_days,
                    ),
                    ScheduleException(
                        start_date=today - timedelta(days=1),
                        end_date=today + timedelta(days=1),
                        schedule_type="Vacation",
                        reason="지금 방학",
                        is_activate=True,
                        **all_days,
                    ),
                    ScheduleException(
                        start_date=today + timedelta(days=10),
                        end_date=today + timedelta(days=20),
                        schedule_type="Vacation",
                        reason="다음 방학",
                        is_activate=True,
                        **all_days,
                    ),
                ]
            )
            db.add(ShuttleRunOverride(schedule_id=10, service_date=today, status="CANCELLED"))
            db.commit()

        self.client = TestClient(self.app)

    def login(self):
        response = self.client.post(
            "/api/admin-v2/auth/login",
            json={"email": "admin@example.com", "password": "secret123"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)

    def schedule_ids(self, schedule_type):
        with self.SessionLocal() as db:
            return sorted(
                schedule_id
                for (schedule_id,) in db.query(Schedule.id).filter(Schedule.schedule_type == schedule_type)
            )

    def count(self, model, *criteria):
        with self.SessionLocal() as db:
            return db.query(model).filter(*criteria).count()

    def test_endpoints_require_admin_session(self):
        self.assertEqual(self.client.delete("/api/admin-v2/shuttle-timetable/Vacation").status_code, 401)
        self.assertEqual(
            self.client.get("/api/admin-v2/shuttle-schedule-types/Vacation/delete-preview").status_code,
            401,
        )
        self.assertEqual(self.client.delete("/api/admin-v2/shuttle-schedule-types/Vacation").status_code, 401)
        self.assertEqual(self.schedule_ids("Vacation"), [10, 11, 12])

    def test_clear_one_route_keeps_other_routes_type_and_exceptions(self):
        self.login()

        response = self.client.delete("/api/admin-v2/shuttle-timetable/Vacation?route_id=1")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted_schedule_count"], 2)
        self.assertEqual(response.json()["route_id"], 1)
        self.assertEqual(self.schedule_ids("Vacation"), [12])
        self.assertEqual(self.count(ScheduleStop, ScheduleStop.schedule_id.in_([10, 11])), 0)
        self.assertEqual(self.count(ShuttleRunOverride), 0)
        self.assertEqual(self.count(ScheduleException), 3)
        self.assertEqual(self.count(ScheduleType, ScheduleType.schedule_type == "Vacation"), 1)

    def test_clear_base_type_timetable_is_allowed(self):
        self.login()

        response = self.client.delete("/api/admin-v2/shuttle-timetable/Weekday")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted_schedule_count"], 1)
        self.assertEqual(self.schedule_ids("Weekday"), [])
        self.assertEqual(self.count(ScheduleType, ScheduleType.schedule_type == "Weekday"), 1)
        self.assertEqual(self.schedule_ids("Vacation"), [10, 11, 12])

    def test_clear_without_schedules_returns_404(self):
        self.login()

        response = self.client.delete("/api/admin-v2/shuttle-timetable/Vacation?route_id=999")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "TIMETABLE_EMPTY")

    def test_delete_preview_counts_what_will_disappear(self):
        self.login()

        response = self.client.get("/api/admin-v2/shuttle-schedule-types/Vacation/delete-preview")

        self.assertEqual(response.status_code, 200)
        preview = response.json()
        self.assertEqual(preview["schedule_type_name"], "방학")
        self.assertFalse(preview["is_base_type"])
        self.assertTrue(preview["applied_today"])
        self.assertEqual(preview["route_count"], 2)
        self.assertEqual(preview["schedule_count"], 3)
        self.assertEqual(preview["run_override_count"], 1)
        self.assertEqual(preview["exception_count"], 3)
        self.assertEqual(preview["past_exception_count"], 1)
        self.assertEqual(preview["active_exception_count"], 1)
        self.assertEqual(preview["upcoming_exception_count"], 1)

    def test_delete_preview_does_not_warn_about_inactive_exceptions(self):
        with self.SessionLocal() as db:
            for exception in db.query(ScheduleException):
                exception.is_activate = False
            db.commit()
        self.login()

        preview = self.client.get("/api/admin-v2/shuttle-schedule-types/Vacation/delete-preview").json()

        self.assertEqual(preview["exception_count"], 3)
        self.assertEqual(preview["active_exception_count"], 0)
        self.assertEqual(preview["upcoming_exception_count"], 0)
        self.assertEqual(preview["past_exception_count"], 3)

    def test_delete_preview_marks_base_type(self):
        self.login()

        preview = self.client.get("/api/admin-v2/shuttle-schedule-types/Weekday/delete-preview").json()

        self.assertTrue(preview["is_base_type"])
        # 오늘은 방학 예외가 적용 중이라 평일 유형이 쓰이지 않는다.
        self.assertFalse(preview["applied_today"])

    def test_delete_preview_unknown_type_returns_404(self):
        self.login()

        response = self.client.get("/api/admin-v2/shuttle-schedule-types/Nope/delete-preview")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "SCHEDULE_TYPE_NOT_FOUND")

    def test_delete_type_removes_schedules_exceptions_and_type(self):
        self.login()

        response = self.client.delete("/api/admin-v2/shuttle-schedule-types/Vacation")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted_schedule_count"], 3)
        self.assertEqual(response.json()["deleted_exception_count"], 3)
        self.assertEqual(self.schedule_ids("Vacation"), [])
        self.assertEqual(self.count(ScheduleStop, ScheduleStop.schedule_id.in_([10, 11, 12])), 0)
        self.assertEqual(self.count(ScheduleException), 0)
        self.assertEqual(self.count(ShuttleRunOverride), 0)
        self.assertEqual(self.count(ScheduleType, ScheduleType.schedule_type == "Vacation"), 0)
        self.assertEqual(self.schedule_ids("Weekday"), [20])

    def test_delete_base_type_is_refused_and_changes_nothing(self):
        self.login()

        response = self.client.delete("/api/admin-v2/shuttle-schedule-types/Weekday")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "BASE_SCHEDULE_TYPE")
        self.assertEqual(self.schedule_ids("Weekday"), [20])
        self.assertEqual(self.count(ScheduleType, ScheduleType.schedule_type == "Weekday"), 1)


if __name__ == "__main__":
    unittest.main()
