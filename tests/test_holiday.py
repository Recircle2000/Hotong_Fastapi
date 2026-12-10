import os
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)

from models import Base
from models.holiday import Holiday
from models.schedule_types import ScheduleException, ScheduleType
from routers.shuttle import resolve_schedule_type
from services.holiday import (
    HolidaySyncError,
    apply_kasi_holidays,
    is_holiday,
    parse_kasi_response,
)


def _kasi_payload(items, result_code="00"):
    return {
        "response": {
            "header": {"resultCode": result_code, "resultMsg": "NORMAL SERVICE."},
            "body": {"items": items, "numOfRows": 100, "pageNo": 1, "totalCount": 0},
        }
    }


class ParseKasiResponseTests(unittest.TestCase):
    def test_list_of_items_keeps_only_days_off(self):
        payload = _kasi_payload(
            {
                "item": [
                    {"locdate": 20271225, "isHoliday": "Y", "dateName": "기독탄신일"},
                    {"locdate": 20271227, "isHoliday": "Y", "dateName": "대체공휴일(기독탄신일)"},
                    {"locdate": 20270717, "isHoliday": "N", "dateName": "제헌절"},
                ]
            }
        )
        self.assertEqual(
            parse_kasi_response(payload),
            {date(2027, 12, 25): "기독탄신일", date(2027, 12, 27): "대체공휴일(기독탄신일)"},
        )

    def test_single_item_comes_as_object(self):
        payload = _kasi_payload({"item": {"locdate": 20270101, "isHoliday": "Y", "dateName": "1월1일"}})
        self.assertEqual(parse_kasi_response(payload), {date(2027, 1, 1): "1월1일"})

    def test_empty_items_comes_as_empty_string(self):
        self.assertEqual(parse_kasi_response(_kasi_payload("")), {})

    def test_two_holidays_on_one_day_are_merged(self):
        payload = _kasi_payload(
            {
                "item": [
                    {"locdate": 20250505, "isHoliday": "Y", "dateName": "어린이날"},
                    {"locdate": 20250505, "isHoliday": "Y", "dateName": "부처님오신날"},
                ]
            }
        )
        self.assertEqual(parse_kasi_response(payload), {date(2025, 5, 5): "어린이날, 부처님오신날"})

    def test_error_result_code_raises(self):
        with self.assertRaises(HolidaySyncError):
            parse_kasi_response(_kasi_payload("", result_code="30"))

    def test_unexpected_shape_raises(self):
        with self.assertRaises(HolidaySyncError):
            parse_kasi_response({"OpenAPI_ServiceResponse": {}})


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(
            bind=self.engine,
            tables=[ScheduleType.__table__, ScheduleException.__table__, Holiday.__table__],
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.patchers = [
            patch("routers.shuttle.get_cache", return_value=None),
            patch("routers.shuttle.set_cache"),
            patch("services.holiday.get_cache", return_value=None),
            patch("services.holiday.set_cache"),
        ]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self):
        for patcher in self.patchers:
            patcher.stop()
        self.engine.dispose()
        os.close(self.db_fd)
        os.unlink(self.db_path)


class ApplyKasiHolidaysTests(DatabaseTestCase):
    def test_sync_keeps_manual_rows_and_admin_switches(self):
        with self.SessionLocal() as db:
            db.add_all(
                [
                    Holiday(holiday_date=date(2027, 1, 1), name="옛 이름", source="kasi", is_active=False),
                    Holiday(holiday_date=date(2027, 3, 2), name="개교기념일", source="manual", is_active=True),
                    Holiday(holiday_date=date(2027, 6, 3), name="취소된 임시공휴일", source="kasi", is_active=True),
                ]
            )
            db.commit()

            summary = apply_kasi_holidays(
                db,
                2027,
                {date(2027, 1, 1): "1월1일", date(2027, 12, 27): "대체공휴일(기독탄신일)"},
            )
            db.commit()

            rows = {row.holiday_date: row for row in db.query(Holiday)}

        self.assertEqual(summary, {"added": 1, "updated": 1, "removed": 1})
        self.assertEqual(rows[date(2027, 1, 1)].name, "1월1일")
        self.assertFalse(rows[date(2027, 1, 1)].is_active)  # 관리자가 끈 상태는 유지
        self.assertEqual(rows[date(2027, 3, 2)].source, "manual")  # 관리자가 넣은 행은 남음
        self.assertNotIn(date(2027, 6, 3), rows)  # API에서 사라진 날은 지움
        self.assertTrue(rows[date(2027, 12, 27)].is_active)

    def test_empty_response_changes_nothing(self):
        with self.SessionLocal() as db:
            db.add(Holiday(holiday_date=date(2028, 1, 1), name="1월1일", source="kasi", is_active=True))
            db.commit()
            summary = apply_kasi_holidays(db, 2028, {})
            db.commit()
            self.assertEqual(db.query(Holiday).count(), 1)
        self.assertEqual(summary, {"added": 0, "updated": 0, "removed": 0})

    def test_inactive_holiday_is_not_a_holiday(self):
        with self.SessionLocal() as db:
            db.add_all(
                [
                    Holiday(holiday_date=date(2027, 2, 9), name="대체공휴일(설날)", source="kasi", is_active=True),
                    Holiday(holiday_date=date(2027, 5, 1), name="노동절", source="kasi", is_active=False),
                ]
            )
            db.commit()
            self.assertTrue(is_holiday(db, date(2027, 2, 9)))
            self.assertFalse(is_holiday(db, date(2027, 5, 1)))
            self.assertFalse(is_holiday(db, date(2027, 2, 10)))


class ResolveScheduleTypeWithHolidaysTests(DatabaseTestCase):
    """운영 중인 겨울방학 설정(2026-12-21~2027-02-26)을 그대로 옮긴 시나리오."""

    def setUp(self):
        super().setUp()
        with self.SessionLocal() as db:
            db.add_all(
                [
                    ScheduleType(schedule_type="Weekday", schedule_type_name="평일(월~목)", is_activate=True),
                    ScheduleType(schedule_type="Weekday_friday", schedule_type_name="금요일", is_activate=True),
                    ScheduleType(schedule_type="Saturday", schedule_type_name="토요일", is_activate=True),
                    ScheduleType(schedule_type="Holiday", schedule_type_name="일요일·공휴일", is_activate=True),
                    ScheduleType(schedule_type="Vacation2026_1", schedule_type_name="방학(월-금)", is_activate=True),
                    ScheduleType(schedule_type="Not_running", schedule_type_name="미운행", is_activate=True),
                ]
            )
            db.add_all(
                [
                    ScheduleException(
                        id=45, start_date=date(2026, 12, 21), end_date=date(2027, 2, 26),
                        schedule_type="Vacation2026_1", is_activate=True,
                        include_weekday=True, include_weekday_friday=True,
                        include_saturday=False, include_sunday=False, include_holiday=False,
                    ),
                    ScheduleException(
                        id=47, start_date=date(2026, 12, 21), end_date=date(2027, 2, 26),
                        schedule_type="Not_running", is_activate=True,
                        include_weekday=False, include_weekday_friday=False,
                        include_saturday=True, include_sunday=True, include_holiday=True,
                    ),
                ]
            )
            db.add_all(
                [
                    Holiday(holiday_date=date(2026, 12, 25), name="기독탄신일", source="kasi", is_active=True),
                    Holiday(holiday_date=date(2027, 1, 1), name="1월1일", source="kasi", is_active=True),
                    Holiday(holiday_date=date(2027, 2, 9), name="대체공휴일(설날)", source="kasi", is_active=True),
                    Holiday(holiday_date=date(2027, 5, 13), name="부처님오신날", source="kasi", is_active=True),
                ]
            )
            db.commit()

    def resolve(self, day):
        with self.SessionLocal() as db:
            return resolve_schedule_type(db, day)[0]

    def test_friday_holiday_in_vacation_is_not_running(self):
        self.assertEqual(self.resolve(date(2026, 12, 25)), "Not_running")
        self.assertEqual(self.resolve(date(2027, 1, 1)), "Not_running")

    def test_substitute_holiday_in_vacation_is_not_running(self):
        self.assertEqual(self.resolve(date(2027, 2, 9)), "Not_running")

    def test_ordinary_vacation_days_keep_vacation_schedule(self):
        self.assertEqual(self.resolve(date(2026, 12, 24)), "Vacation2026_1")  # 목
        self.assertEqual(self.resolve(date(2026, 12, 18)), "Weekday_friday")  # 방학 전 금
        self.assertEqual(self.resolve(date(2027, 1, 8)), "Vacation2026_1")  # 금
        self.assertEqual(self.resolve(date(2026, 12, 26)), "Not_running")  # 토

    def test_weekday_holiday_without_exception_uses_holiday_schedule(self):
        self.assertEqual(self.resolve(date(2027, 5, 13)), "Holiday")  # 목

    def test_shorter_exception_wins_even_if_created_earlier(self):
        with self.SessionLocal() as db:
            db.add(
                ScheduleException(
                    id=10, start_date=date(2026, 12, 24), end_date=date(2026, 12, 24),
                    schedule_type="Not_running", is_activate=True,
                    include_weekday=True, include_weekday_friday=True,
                    include_saturday=True, include_sunday=True, include_holiday=True,
                )
            )
            db.commit()
        self.assertEqual(self.resolve(date(2026, 12, 24)), "Not_running")
        self.assertEqual(self.resolve(date(2026, 12, 23)), "Vacation2026_1")


if __name__ == "__main__":
    unittest.main()
