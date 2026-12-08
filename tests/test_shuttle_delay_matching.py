import unittest
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.shuttle_delay_matching import (
    Observation,
    Run,
    RunStop,
    SkipProneStop,
    compute_route_delays,
    compute_route_stop_live,
    is_public_item,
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

    def __call__(self, device, station, hhmm, report_type="ARRIVED", mode="WAITING", hint=None, waited=None, full=False):
        obs = Observation(
            waited_minutes=waited,
            full=full,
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


class IsolatedRunTests(unittest.TestCase):
    """배차 간격이 좁으면 지연이 어느 회차 것인지 모르므로 앱에 보내지 않는다."""

    def setUp(self):
        self.obs = ObsFactory()

    def test_close_runs_delay_is_not_public(self):
        # 15분 간격: 08:30 회차가 6분 늦은 건지 08:45 회차가 9분 이른 건지 정류장에서는 모른다.
        runs = [run(1, "08:30"), run(2, "08:45")]
        result = compute_route_delays(
            runs, [self.obs(1, 2, "08:46"), self.obs(2, 2, "08:46")], now=at("08:50"), min_reporters=2
        )
        delayed = [item for item in result.items if item["status"] == "delayed"]
        self.assertTrue(delayed)
        self.assertFalse(any(item["isolated"] for item in delayed))
        self.assertFalse(any(is_public_item(item) for item in delayed))

    def test_sparse_runs_delay_is_public(self):
        runs = [run(1, "08:30"), run(2, "09:00")]
        result = compute_route_delays(
            runs, [self.obs(1, 2, "08:48"), self.obs(2, 2, "08:48")], now=at("08:50"), min_reporters=2
        )
        item = items_by_id(result)[1]
        self.assertTrue(item["isolated"])
        self.assertTrue(is_public_item(item))

    def test_cancellations_are_always_public(self):
        self.assertTrue(is_public_item({"status": "cancelled"}))
        self.assertTrue(is_public_item({"status": "suspected_cancelled"}))
        self.assertFalse(is_public_item({"status": "not_yet"}))
        self.assertFalse(is_public_item({"status": "skipped"}))

    def test_waited_minutes_limits_runs_marked_not_yet(self):
        # 08:30 회차는 정류장2에 08:40, 08:40 회차는 08:50. 08:52에 "5분째"면 08:47 이후 예정만 늦은 것이다.
        runs = [run(1, "08:30"), run(2, "08:40")]
        result = compute_route_delays(
            runs, [self.obs(1, 2, "08:52", "NOT_YET", waited=5)], now=at("08:52"), min_reporters=2
        )
        self.assertEqual([item["schedule_id"] for item in result.items], [2])
        without_wait = compute_route_delays(
            runs, [self.obs(1, 2, "08:52", "NOT_YET")], now=at("08:52"), min_reporters=2
        )
        self.assertEqual([item["schedule_id"] for item in without_wait.items], [1, 2])


class EarlyDepartureTests(unittest.TestCase):
    def setUp(self):
        self.obs = ObsFactory()
        # 정류장2 예정 08:40, 다음 회차는 한 시간 뒤
        self.runs = [run(1, "08:30"), run(2, "09:30")]

    def compute(self, waited):
        observations = [self.obs(device, 2, "08:56", "NOT_YET", waited=waited) for device in (1, 2)]
        return compute_route_delays(self.runs, observations, now=at("08:56"), min_reporters=2)

    def test_waiting_from_just_before_scheduled_does_not_count(self):
        # 08:41부터 기다렸으면 08:40 버스가 조금 일찍 떠났을 수 있다.
        self.assertEqual(self.compute(waited=15).items, [])
        # 08:38부터면 예정보다 2분 일찍 와 있었으니 여유 3분 안이라 여전히 세지 않는다.
        self.assertEqual(self.compute(waited=18).items, [])

    def test_waiting_well_before_scheduled_counts(self):
        # 08:36부터 기다렸으면 08:40 회차가 안 왔다고 본다.
        item = items_by_id(self.compute(waited=20))[1]
        self.assertEqual(item["status"], "suspected_cancelled")


class StopLiveTests(unittest.TestCase):
    def setUp(self):
        self.obs = ObsFactory()
        # 10분 간격, 정류장 1→2→3→4 사이 10분
        self.runs = [run(1, "08:30"), run(2, "08:40"), run(3, "08:50")]

    def live(self, observations, now="09:00", runs=None, **kwargs):
        stops = compute_route_stop_live(runs or self.runs, observations, now=at(now), **kwargs)
        return {stop["station_id"]: stop for stop in stops}

    def test_empty_stops_are_omitted(self):
        self.assertEqual(self.live([]), {})

    def test_arrivals_within_three_minutes_are_one_bus(self):
        live = self.live(
            [
                self.obs(1, 2, "08:41"),
                self.obs(2, 2, "08:43"),
                self.obs(3, 2, "08:52", mode="RIDING"),
            ]
        )
        last = live[2]["last_bus"]
        self.assertEqual(last["at"], at("08:52"))
        self.assertEqual(last["reporters"], 1)
        self.assertTrue(last["rider"])

        live = self.live([self.obs(1, 2, "08:41"), self.obs(2, 2, "08:43", full=True)])
        self.assertEqual(live[2]["last_bus"], {"at": at("08:41"), "reporters": 2, "rider": False, "full": True})

    def test_old_reports_are_ignored(self):
        self.assertEqual(self.live([self.obs(1, 2, "07:50")], now="09:00"), {})

    def test_not_yet_since_uses_waited_minutes_and_chains_reporters(self):
        live = self.live(
            [
                self.obs(1, 2, "08:50", "NOT_YET", waited=10),
                self.obs(2, 2, "08:55", "NOT_YET", waited=5),
                self.obs(1, 2, "08:58", "NOT_YET", waited=15),
            ]
        )
        self.assertEqual(live[2]["not_yet"], {"since": at("08:40"), "count": 2, "as_of": at("08:58")})

    def test_not_yet_with_gap_is_not_chained(self):
        # 08:46~08:56 사이 아무도 보지 않았으므로 08:40부터라고 할 수 없다.
        live = self.live(
            [self.obs(1, 2, "08:45", "NOT_YET", waited=5), self.obs(2, 2, "08:58", "NOT_YET", waited=2)]
        )
        self.assertEqual(live[2]["not_yet"]["since"], at("08:56"))
        self.assertEqual(live[2]["not_yet"]["count"], 1)

    def test_old_row_without_waited_minutes_is_a_point(self):
        live = self.live([self.obs(1, 2, "08:55", "NOT_YET")])
        self.assertEqual(live[2]["not_yet"]["since"], at("08:55"))

    def test_arrival_resets_not_yet_and_since_is_not_before_it(self):
        live = self.live([self.obs(1, 2, "08:50", "NOT_YET", waited=5), self.obs(2, 2, "08:52")])
        self.assertIsNone(live[2]["not_yet"])
        live = self.live([self.obs(2, 2, "08:52"), self.obs(1, 2, "08:58", "NOT_YET", waited=15)])
        self.assertEqual(live[2]["not_yet"]["since"], at("08:52"))

    def test_approaching_eta_from_upstream(self):
        live = self.live([self.obs(1, 1, "08:52", mode="RIDING")], now="08:55")
        approaching = live[3]["approaching"]
        self.assertEqual(approaching["from_station_id"], 1)
        self.assertEqual(approaching["seen_at"], at("08:52"))
        self.assertEqual(approaching["eta"], at("09:12"))
        self.assertTrue(approaching["rider"])
        self.assertEqual(live[2]["approaching"]["eta"], at("09:02"))
        self.assertIsNone(live[1]["approaching"])

    def test_same_bus_seen_at_two_stops_uses_nearest(self):
        live = self.live([self.obs(1, 1, "08:52", mode="RIDING"), self.obs(1, 2, "09:03", mode="RIDING")], now="09:04")
        approaching = live[3]["approaching"]
        self.assertEqual(approaching["from_station_id"], 2)
        self.assertEqual(approaching["eta"], at("09:13"))

    def test_arrival_at_stop_clears_approaching(self):
        live = self.live([self.obs(1, 1, "08:52"), self.obs(2, 2, "09:00")], now="09:01")
        self.assertIsNone(live[2]["approaching"])
        # 정류장2에서 본 버스가 정류장3으로 온다.
        self.assertEqual(live[3]["approaching"]["from_station_id"], 2)

    def test_stale_approaching_is_dropped(self):
        live = self.live([self.obs(1, 1, "08:30")], now="09:05")
        # 정류장2 예상 08:40은 10분 넘게 지났고, 정류장4 예상 09:00은 아직 보여 준다.
        self.assertIsNone(live.get(2, {}).get("approaching"))
        self.assertEqual(live[4]["approaching"]["eta"], at("09:00"))

    def test_loop_route_uses_stop_after_upstream(self):
        loop = [run(1, "08:30", stations=(1, 2, 3, 1)), run(2, "09:00", stations=(1, 2, 3, 1))]
        live = self.live([self.obs(1, 3, "08:50", mode="RIDING")], now="08:51", runs=loop)
        # 정류장3 다음의 정류장1(종점)은 10분 뒤
        self.assertEqual(live[1]["approaching"]["eta"], at("09:00"))

    def test_skipped_by_rider(self):
        live = self.live([self.obs(1, 3, "08:55", "PASSED_BY", "RIDING")])
        self.assertEqual(live[3]["skipped"], {"at": at("08:55"), "count": 1})
        # 그 뒤 버스가 서면 지난 일이다.
        live = self.live([self.obs(1, 3, "08:55", "PASSED_BY", "RIDING"), self.obs(2, 3, "08:58")])
        self.assertIsNone(live[3]["skipped"])

    def test_downstream_rider_estimates_pass_and_cuts_not_yet(self):
        live = self.live(
            [
                self.obs(1, 2, "08:44", "NOT_YET", waited=5),
                self.obs(2, 2, "08:58", "NOT_YET", waited=15),
                self.obs(3, 3, "08:55", mode="RIDING"),
            ]
        )
        self.assertEqual(
            live[2]["passed_estimate"],
            {"at": at("08:45"), "from_station_id": 3, "seen_at": at("08:55"), "reporters": 1, "rider": True},
        )
        # 08:44 제보는 그 뒤 버스가 지나가 사라지고, 08:43부터라던 구간은 08:45로 잘린다.
        self.assertEqual(live[2]["not_yet"], {"since": at("08:45"), "count": 1, "as_of": at("08:58")})

    def test_pass_estimate_skips_bus_seen_here(self):
        live = self.live([self.obs(1, 2, "08:46"), self.obs(2, 3, "08:55", mode="RIDING")])
        self.assertIsNone(live[2]["passed_estimate"])
        self.assertEqual(live[2]["last_bus"]["at"], at("08:46"))

    def test_pass_estimate_clears_approaching(self):
        upstream = self.obs(1, 1, "08:40", full=True)
        self.assertEqual(self.live([upstream])[2]["approaching"]["eta"], at("08:50"))
        live = self.live([upstream, self.obs(2, 3, "08:59", mode="RIDING")])
        self.assertIsNone(live[2]["approaching"])
        self.assertEqual(live[2]["passed_estimate"]["at"], at("08:49"))

    def test_same_bus_prefers_rider_sighting(self):
        live = self.live([self.obs(1, 1, "08:52", mode="RIDING"), self.obs(2, 2, "09:02", full=True)], now="09:04")
        approaching = live[3]["approaching"]
        self.assertEqual(approaching["from_station_id"], 1)
        self.assertTrue(approaching["rider"])

    def test_upstream_not_yet_goes_to_nearest_downstream(self):
        observations = [
            self.obs(1, 1, "08:57", "NOT_YET", waited=5),
            self.obs(2, 2, "08:58", "NOT_YET", waited=5),
        ]
        live = self.live(observations)
        self.assertEqual(
            live[3]["upstream_not_yet"], {"station_id": 2, "since": at("08:53"), "count": 1, "as_of": at("08:58"), "travel_minutes": 10}
        )
        self.assertEqual(live[4]["upstream_not_yet"]["station_id"], 2)
        self.assertEqual(live[4]["upstream_not_yet"]["travel_minutes"], 20)
        self.assertEqual(live[2]["upstream_not_yet"]["station_id"], 1)
        self.assertIsNone(live[1]["upstream_not_yet"])
        # 정류장2가 기다리기 시작한 뒤의 버스가 여기 왔으면 정류장2 것은 알리지 않는다.
        # 그 버스는 정류장1을 08:44쯤 지났으니 08:52부터 기다린 정류장1 제보는 남는다.
        live = self.live(observations + [self.obs(3, 3, "09:04")], now="09:05")
        self.assertEqual(live[3]["upstream_not_yet"]["station_id"], 1)

    def test_skip_possible(self):
        prone = [SkipProneStop(station_id=2, start=time(8, 0), end=time(9, 30))]
        live = self.live([self.obs(1, 2, "08:55")], skip_prone=prone)
        self.assertTrue(live[2]["skip_possible"])
        self.assertFalse(live[3]["skip_possible"])


if __name__ == "__main__":
    unittest.main()
