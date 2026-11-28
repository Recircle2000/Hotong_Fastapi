import unittest
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.shuttle_delay_matching import (
    Observation,
    Run,
    RunStop,
    SkipProneStop,
    compute_route_delays,
)


KST = ZoneInfo("Asia/Seoul")
DAY = datetime(2026, 11, 9, tzinfo=KST)


def at(hhmm: str) -> datetime:
    hour, minute = map(int, hhmm.split(":"))
    return DAY.replace(hour=hour, minute=minute)


def run(schedule_id: int, start: str, stations=(1, 2, 3, 4), step: int = 10, route_id: int = 1) -> Run:
    base = at(start)
    return Run(
        schedule_id=schedule_id,
        route_id=route_id,
        stops=tuple(
            RunStop(stop_order=index + 1, station_id=station, scheduled=base + timedelta(minutes=step * index))
            for index, station in enumerate(stations)
        ),
    )


class ObsFactory:
    def __init__(self):
        self.next_id = 1

    def __call__(self, device, station, hhmm, report_type="ARRIVED", mode="WAITING", hint=None):
        obs = Observation(
            report_id=self.next_id,
            device_id=device,
            station_id=station,
            report_type=report_type,
            mode=mode,
            observed_at=at(hhmm),
            hint_schedule_id=hint,
        )
        self.next_id += 1
        return obs


def items_by_id(result):
    return {item["schedule_id"]: item for item in result.items}


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.obs = ObsFactory()

    def compute(self, runs, observations, now="12:00", min_reporters=2, **kwargs):
        return compute_route_delays(runs, observations, now=at(now), min_reporters=min_reporters, **kwargs)

    def test_matches_late_bus_to_earlier_run_and_on_time_bus_to_later_run(self):
        runs = [run(1, "08:30"), run(2, "08:45")]
        late = self.compute(runs, [self.obs(1, 1, "08:40"), self.obs(2, 1, "08:40")])
        self.assertEqual(late.report_matches[1].schedule_id, 1)
        self.assertEqual(items_by_id(late)[1]["delay_minutes"], 10)
        self.assertTrue(items_by_id(late)[1]["confirmed"])

        on_time = self.compute(runs, [self.obs(1, 1, "08:44")])
        self.assertEqual(on_time.report_matches[3].schedule_id, 2)
        # 1분 이른 도착은 3분 미만이라 표시하지 않는다.
        self.assertEqual(on_time.items, [])

    def test_ambiguous_between_close_runs_is_not_used(self):
        runs = [run(1, "09:10"), run(2, "09:13")]
        result = self.compute(runs, [self.obs(1, 1, "09:13"), self.obs(2, 1, "09:13")])
        self.assertTrue(result.report_matches[1].ambiguous)
        self.assertIsNone(result.report_matches[1].schedule_id)
        self.assertEqual(result.items, [])

    def test_single_waiting_reporter_is_unconfirmed(self):
        result = self.compute([run(1, "08:30")], [self.obs(1, 2, "08:48")])
        item = items_by_id(result)[1]
        self.assertEqual(item["status"], "delayed")
        self.assertEqual(item["delay_minutes"], 8)
        self.assertFalse(item["confirmed"])
        self.assertEqual(item["reporter_count"], 1)

    def test_disagreeing_reporters_do_not_confirm(self):
        result = self.compute([run(1, "08:30")], [self.obs(1, 2, "08:45"), self.obs(2, 3, "09:05")])
        item = items_by_id(result)[1]
        # 가장 뒤 정류장(3번 순서) 값이 대표값
        self.assertEqual(item["delay_minutes"], 15)
        self.assertFalse(item["confirmed"])

    def test_delay_propagates_from_latest_observed_stop(self):
        result = self.compute([run(1, "08:30")], [self.obs(1, 2, "08:48"), self.obs(2, 2, "08:48")])
        item = items_by_id(result)[1]
        self.assertEqual(
            item["stop_delays"],
            [
                {"stop_order": 2, "delay_minutes": 8},
                {"stop_order": 3, "delay_minutes": 8},
                {"stop_order": 4, "delay_minutes": 8},
            ],
        )
        self.assertEqual(item["as_of"], at("08:48"))

    def test_rider_with_two_stops_confirms_alone(self):
        runs = [run(1, "08:30")]
        one_stop = self.compute(runs, [self.obs(1, 1, "08:36", mode="RIDING")])
        self.assertFalse(items_by_id(one_stop)[1]["confirmed"])

        two_stops = self.compute(
            runs, [self.obs(1, 1, "08:36", mode="RIDING"), self.obs(1, 2, "08:46", mode="RIDING")]
        )
        item = items_by_id(two_stops)[1]
        self.assertTrue(item["confirmed"])
        self.assertEqual(item["reporter_count"], 1)

    def test_waiting_then_riding_forms_one_trajectory(self):
        result = self.compute(
            [run(1, "08:30")], [self.obs(1, 1, "08:36"), self.obs(1, 2, "08:46", mode="RIDING")]
        )
        self.assertTrue(items_by_id(result)[1]["confirmed"])

    def test_rider_value_wins_over_waiting_value_at_same_stop(self):
        result = self.compute(
            [run(1, "08:30")],
            [
                self.obs(1, 1, "08:35", mode="RIDING"),
                self.obs(1, 2, "08:46", mode="RIDING"),
                self.obs(2, 2, "08:48"),
            ],
        )
        item = items_by_id(result)[1]
        # 기다리는 사람 제보(08:48)는 같은 버스로 묶이고, 값은 탑승자 값(6분)을 쓴다.
        self.assertEqual(item["delay_minutes"], 6)
        self.assertEqual(result.report_matches[3].schedule_id, 1)

    def test_trajectory_splits_on_long_gap(self):
        runs = [run(1, "08:30"), run(2, "10:00")]
        result = self.compute(
            runs,
            [self.obs(1, 1, "08:36", mode="RIDING"), self.obs(1, 2, "10:16", mode="RIDING")],
        )
        self.assertEqual(result.report_matches[1].schedule_id, 1)
        self.assertEqual(result.report_matches[2].schedule_id, 2)
        self.assertFalse(items_by_id(result)[1]["confirmed"])

    def test_no_overtaking_at_same_stop(self):
        runs = [run(1, "08:30"), run(2, "08:50")]
        result = self.compute(runs, [self.obs(1, 1, "08:52"), self.obs(2, 1, "08:41")])
        # 08:41 버스가 08:30 회차, 08:52 버스는 08:50 회차
        self.assertEqual(result.report_matches[2].schedule_id, 1)
        self.assertEqual(result.report_matches[1].schedule_id, 2)

    def test_loop_route_uses_nearest_occurrence_of_repeated_station(self):
        loop = run(1, "09:00", stations=(1, 2, 3, 1), step=10)
        result = self.compute([loop], [self.obs(1, 1, "09:35"), self.obs(2, 1, "09:35")])
        item = items_by_id(result)[1]
        self.assertEqual(item["stop_delays"], [{"stop_order": 4, "delay_minutes": 5}])

    def test_early_arrival_is_kept_but_not_shown(self):
        result = self.compute([run(1, "08:30")], [self.obs(1, 2, "08:35"), self.obs(2, 2, "08:35")])
        self.assertEqual(result.report_matches[1].delay_minutes, -5)
        self.assertEqual(result.items, [])


class NotYetTests(unittest.TestCase):
    def setUp(self):
        self.obs = ObsFactory()

    def compute(self, runs, observations, now, min_reporters=2, **kwargs):
        return compute_route_delays(runs, observations, now=at(now), min_reporters=min_reporters, **kwargs)

    def test_not_yet_is_status_only_and_expires(self):
        runs = [run(1, "08:30")]
        observations = [self.obs(1, 2, "08:46", report_type="NOT_YET")]
        item = items_by_id(self.compute(runs, observations, now="08:50"))[1]
        self.assertEqual(item["status"], "not_yet")
        self.assertIsNone(item["delay_minutes"])
        self.assertEqual(item["stop_delays"], [])
        self.assertEqual(
            item["not_yet"],
            {
                "count": 1,
                "as_of": at("08:46"),
                "stops": [{"stop_order": 2, "count": 1, "as_of": at("08:46"), "skip_possible": False}],
            },
        )

        self.assertEqual(self.compute(runs, observations, now="09:07").items, [])

    def test_not_yet_is_split_by_stop(self):
        # 08:30 회차: 정류장 2(08:40), 3(08:50)
        observations = [
            self.obs(1, 2, "08:44", report_type="NOT_YET"),
            self.obs(2, 3, "08:52", report_type="NOT_YET"),
            self.obs(3, 3, "08:53", report_type="NOT_YET"),
        ]
        # 08:55부터는 정류장 2 기준 결행 의심 조건(예정 + 15분)이 되므로 그 전으로 본다.
        item = items_by_id(self.compute([run(1, "08:30")], observations, now="08:54"))[1]
        self.assertEqual(item["not_yet"]["count"], 3)
        self.assertEqual(item["not_yet"]["as_of"], at("08:53"))
        self.assertEqual(
            item["not_yet"]["stops"],
            [
                {"stop_order": 2, "count": 1, "as_of": at("08:44"), "skip_possible": False},
                {"stop_order": 3, "count": 2, "as_of": at("08:53"), "skip_possible": False},
            ],
        )

    def test_not_yet_stop_marks_skip_prone(self):
        prone = [SkipProneStop(station_id=3, start=time(7, 30), end=time(9, 30))]
        observations = [
            self.obs(1, 2, "08:44", report_type="NOT_YET"),
            self.obs(2, 3, "08:52", report_type="NOT_YET"),
        ]
        item = items_by_id(self.compute([run(1, "08:30")], observations, now="08:54", skip_prone=prone))[1]
        self.assertEqual(
            [(stop["stop_order"], stop["skip_possible"]) for stop in item["not_yet"]["stops"]],
            [(2, False), (3, True)],
        )
        self.assertTrue(item["skip_possible"])

    def test_repeated_not_yet_from_same_device_counts_once(self):
        observations = [
            self.obs(1, 2, "08:44", report_type="NOT_YET"),
            self.obs(1, 2, "08:49", report_type="NOT_YET"),
        ]
        item = items_by_id(self.compute([run(1, "08:30")], observations, now="08:50"))[1]
        self.assertEqual(item["not_yet"]["count"], 1)

    def test_arrival_resolves_not_yet(self):
        observations = [
            self.obs(1, 2, "08:44", report_type="NOT_YET"),
            self.obs(2, 2, "08:47"),
        ]
        item = items_by_id(self.compute([run(1, "08:30")], observations, now="08:50"))[1]
        self.assertEqual(item["status"], "delayed")
        self.assertIsNone(item["not_yet"])


class CancellationTests(unittest.TestCase):
    def setUp(self):
        self.obs = ObsFactory()

    def compute(self, runs, observations, now, min_reporters=2, **kwargs):
        return compute_route_delays(runs, observations, now=at(now), min_reporters=min_reporters, **kwargs)

    def not_yets(self, station="2", hhmm="08:52"):
        return [
            self.obs(1, int(station), hhmm, report_type="NOT_YET"),
            self.obs(2, int(station), hhmm, report_type="NOT_YET"),
        ]

    def test_suspected_when_sparse_runs_and_no_arrival(self):
        runs = [run(1, "08:30"), run(2, "09:30")]
        item = items_by_id(self.compute(runs, self.not_yets(), now="08:56"))[1]
        self.assertEqual(item["status"], "suspected_cancelled")
        self.assertEqual(item["cancel_reporter_count"], 2)

    def test_not_suspected_before_grace(self):
        runs = [run(1, "08:30"), run(2, "09:30")]
        item = items_by_id(self.compute(runs, self.not_yets(hhmm="08:50"), now="08:50"))[1]
        self.assertEqual(item["status"], "not_yet")

    def test_not_suspected_when_runs_are_frequent(self):
        runs = [run(1, "08:30"), run(2, "08:40")]
        item = items_by_id(self.compute(runs, self.not_yets(), now="08:56"))[1]
        self.assertNotEqual(item["status"], "suspected_cancelled")

    def test_admin_normal_prevents_suspicion(self):
        runs = [run(1, "08:30"), run(2, "09:30")]
        item = items_by_id(
            self.compute(runs, self.not_yets(), now="08:56", overrides={1: "NORMAL"})
        )[1]
        self.assertEqual(item["status"], "not_yet")

    def test_admin_cancelled_run_is_shown_and_excluded_from_matching(self):
        runs = [run(1, "08:30"), run(2, "08:50")]
        result = self.compute(runs, [self.obs(1, 1, "08:41")], now="09:00", overrides={1: "CANCELLED"})
        items = items_by_id(result)
        self.assertEqual(items[1]["status"], "cancelled")
        # 08:41 도착은 결행 회차가 아니라 08:50 회차(9분 이른 도착)로 붙는다.
        self.assertEqual(result.report_matches[1].schedule_id, 2)

    def test_suspected_run_is_excluded_and_bus_rematched_to_next_run(self):
        runs = [run(1, "08:30"), run(2, "08:50", stations=(1, 2, 3, 4))]
        observations = [
            self.obs(1, 1, "08:46", report_type="NOT_YET"),
            self.obs(2, 1, "08:47", report_type="NOT_YET"),
        ]
        # 다음 회차와 간격 20분이라 의심 가능
        result = self.compute(runs, observations, now="08:47")
        self.assertEqual(items_by_id(result)[1]["status"], "suspected_cancelled")

    def test_arrival_matched_clears_suspicion(self):
        runs = [run(1, "08:30"), run(2, "09:30")]
        observations = self.not_yets() + [self.obs(3, 3, "08:58")]
        item = items_by_id(self.compute(runs, observations, now="09:00"))[1]
        self.assertEqual(item["status"], "delayed")


class SkipTests(unittest.TestCase):
    def setUp(self):
        self.obs = ObsFactory()

    def compute(self, runs, observations, now, min_reporters=2, **kwargs):
        return compute_route_delays(runs, observations, now=at(now), min_reporters=min_reporters, **kwargs)

    def test_rider_skip_notice_is_unconfirmed_and_resolves_not_yet(self):
        runs = [run(1, "08:30"), run(2, "09:30")]
        observations = [
            self.obs(9, 3, "08:42", report_type="PASSED_BY", mode="RIDING", hint=1),
            self.obs(1, 3, "08:52", report_type="NOT_YET"),
            self.obs(2, 3, "08:52", report_type="NOT_YET"),
        ]
        item = items_by_id(self.compute(runs, observations, now="09:10"))[1]
        self.assertEqual(item["status"], "skipped")
        self.assertEqual(item["skipped_stops"], [{"stop_order": 3, "count": 1, "confirmed": False}])
        self.assertIsNone(item["not_yet"])

    def test_skip_confirmed_by_confirmed_rider_trajectory(self):
        runs = [run(1, "08:30")]
        observations = [
            self.obs(9, 1, "08:31", mode="RIDING"),
            self.obs(9, 2, "08:41", mode="RIDING"),
            self.obs(9, 3, "08:42", report_type="PASSED_BY", mode="RIDING"),
        ]
        item = items_by_id(self.compute(runs, observations, now="08:45"))[1]
        self.assertEqual(item["skipped_stops"], [{"stop_order": 3, "count": 1, "confirmed": True}])

    def test_skip_prone_stop_blocks_suspicion(self):
        runs = [run(1, "08:30"), run(2, "09:30")]
        observations = [
            self.obs(1, 3, "08:52", report_type="NOT_YET"),
            self.obs(2, 3, "08:52", report_type="NOT_YET"),
        ]
        prone = [SkipProneStop(station_id=3, start=time(7, 30), end=time(9, 30))]
        item = items_by_id(self.compute(runs, observations, now="09:00", skip_prone=prone))[1]
        self.assertEqual(item["status"], "not_yet")
        self.assertTrue(item["skip_possible"])


if __name__ == "__main__":
    unittest.main()
