import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from models.subway_schedule import SubwaySchedule  # noqa: E402
from routers import subway  # noqa: E402

KEY = ("아산", "하행", "주말")


def response(*times: str, total: int | None = None) -> dict:
    items = [{"trainno": f"K{i}", "trainDptreTm": t, "arvlStnNm": "신창"} for i, t in enumerate(times, 100)]
    return {"response": {"body": {"items": {"item": items}, "totalCount": len(items) if total is None else total}}}


class SubwayScheduleRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SubwaySchedule.__table__.create(engine)
        self.Session = sessionmaker(bind=engine)
        self.sleep = AsyncMock()
        self.cache = {}
        for target, value in (
            ("SessionLocal", self.Session),
            ("set_cache", lambda key, value, ttl: self.cache.update({key: value})),
        ):
            patcher = patch.object(subway, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(subway.asyncio, "sleep", self.sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(engine.dispose)

    def seed(self, *keys, time: str = "09:00:00") -> None:
        with self.Session() as db:
            for station, direction, day_type in keys:
                db.add(SubwaySchedule(
                    train_no="K1", station_name=station, up_down_type=direction, day_type=day_type, departure_time=time
                ))
            db.commit()

    def times(self, key) -> list[str]:
        with self.Session() as db:
            rows = db.query(SubwaySchedule).filter_by(station_name=key[0], up_down_type=key[1], day_type=key[2])
            return sorted(row.departure_time for row in rows)

    def refresh(self, keys, answer):
        """answer(key, 그 시간표를 몇 번째 받는지)로 API를 흉내 낸다."""
        self.calls = []

        async def fetch(line, station, direction, day_type):
            key = (station, direction, day_type)
            self.calls.append(key)
            result = answer(key, self.calls.count(key))
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(subway, "fetch_train_schedule", fetch):
            return asyncio.run(subway.refresh_schedules_with_retry(keys))

    def waits(self) -> list[int]:
        return [c.args[0] // 60 for c in self.sleep.call_args_list if c.args[0] >= 60]

    def test_failed_schedule_keeps_old_data_and_only_it_is_retried(self) -> None:
        self.seed(*subway.SCHEDULE_KEYS)
        failed = self.refresh(
            subway.SCHEDULE_KEYS, lambda key, n: None if key == KEY and n == 1 else response("10:00:00", "11:00:00")
        )
        self.assertEqual(failed, [])
        self.assertEqual(self.calls, [*subway.SCHEDULE_KEYS, KEY])
        self.assertEqual(self.waits(), [5])
        for key in subway.SCHEDULE_KEYS:
            self.assertEqual(self.times(key), ["10:00:00", "11:00:00"])
        self.assertIn("subway:cheonan_starting_trains", self.cache)

    def test_gives_up_after_retries_without_deleting(self) -> None:
        self.seed(KEY)
        self.assertEqual(self.refresh([KEY], lambda key, n: None), [KEY])
        self.assertEqual(self.waits(), list(subway.SCHEDULE_RETRY_MINUTES))
        self.assertEqual(self.times(KEY), ["09:00:00"])

    def test_broken_or_partial_responses_are_failures(self) -> None:
        for bad in (
            None, [], {}, {"response": {}}, {"response": {"body": {"items": ""}}}, response(),
            response("10:00:00", total=2), response(*["10:00:00"] * 200, total=201), {"RESULT": {"CODE": "ERROR-500"}}, RuntimeError("boom"),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.refresh([KEY], lambda key, n: bad), [KEY])

        old_shape = {"getTrainSch": {"list_total_count": 1, "row": [{"trainNo": "K1", "trainDptreTm": "10:00:00"}]}}
        self.assertEqual(self.refresh([KEY], lambda key, n: old_shape), [])
        # 한 편뿐이면 목록이 아니라 하나로 올 수 있다.
        single = {"response": {"body": {"items": {"item": {"trainno": "K1", "trainDptreTm": "12:00:00"}}, "totalCount": 1}}}
        self.assertEqual(self.refresh([KEY], lambda key, n: single), [])
        self.assertEqual(self.times(KEY), ["12:00:00"])

    def test_save_failure_rolls_back(self) -> None:
        self.seed(KEY)
        with patch.object(subway.Session, "bulk_save_objects", side_effect=RuntimeError("db")):
            self.assertEqual(self.refresh([KEY], lambda key, n: response("10:00:00")), [KEY])
        self.assertEqual(self.times(KEY), ["09:00:00"])

    def test_startup_fills_only_missing_then_daily_updates_all(self) -> None:
        self.seed(*(key for key in subway.SCHEDULE_KEYS if key != KEY))
        self.assertEqual(subway.get_missing_schedule_keys(), [KEY])

        async def run() -> list:
            refresh = AsyncMock(side_effect=[[], asyncio.CancelledError])
            with patch.object(subway, "refresh_schedules_with_retry", refresh):
                with self.assertRaises(asyncio.CancelledError):
                    await subway.update_schedule_cache_daily()
            return [c.args[0] for c in refresh.call_args_list]

        self.assertEqual(asyncio.run(run()), [[KEY], subway.SCHEDULE_KEYS])


if __name__ == "__main__":
    unittest.main()
