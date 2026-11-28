"""셔틀 지연 제보를 회차에 맞추고 지연을 계산하는 순수 함수.

이용자는 자기가 탈 버스가 몇 시 회차인지 모르므로 "어느 정류장에 버스가 방금 왔다"만 제보한다.
여기서는 그날 노선의 회차 시간표와 제보들을 받아 어느 회차의 관측인지 정하고,
회차별 지연·미도착·결행 의심·만차 직행 상태를 만든다. DB나 시계에 기대지 않아 단위 테스트한다.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Callable, Iterable


# 서로 다른 제보가 같은 지연을 말한다고 보는 허용 오차(분)
AGREE_TOLERANCE_MIN = 3
# 이보다 작은 지연은 정상 범위로 보고 표시하지 않는다(분)
MIN_DISPLAY_DELAY_MIN = 3
# 셔틀이 일찍 오는 일은 드물어 이른 관측은 비용을 크게 친다
EARLY_PENALTY = 4
CANDIDATE_MIN_DELAY = -10
CANDIDATE_MAX_DELAY = 60
# 1순위와 2순위 회차 비용 차이가 이 이하면 어느 회차인지 모르는 것으로 본다
AMBIGUITY_MARGIN = 3
HINT_BONUS = 1
# 같은 정류장에서 이 시간 안의 제보는 버스 1대로 묶는다(분)
EVENT_CLUSTER_MIN = 3
TRAJECTORY_GAP = timedelta(minutes=30)
NOT_YET_WINDOW = timedelta(minutes=20)
CANCEL_GRACE = timedelta(minutes=15)
# 앞뒤 회차가 이보다 가까우면 결행과 지연을 구분할 수 없어 결행 의심을 하지 않는다
CANCEL_MIN_GAP = timedelta(minutes=20)
# 탑승자의 직행 예고는 정류장에 닿기 전에도 들어온다(분)
SKIP_MIN_DELAY = -30
SKIP_TRAJECTORY_WINDOW = timedelta(minutes=30)

ARRIVED = "ARRIVED"
NOT_YET = "NOT_YET"
PASSED_BY = "PASSED_BY"
RIDING = "RIDING"
WAITING = "WAITING"

OVERRIDE_CANCELLED = "CANCELLED"
OVERRIDE_NORMAL = "NORMAL"


@dataclass(frozen=True)
class RunStop:
    stop_order: int
    station_id: int
    scheduled: datetime


@dataclass(frozen=True)
class Run:
    schedule_id: int
    route_id: int
    stops: tuple[RunStop, ...]

    def stops_at(self, station_id: int) -> list[RunStop]:
        return [stop for stop in self.stops if stop.station_id == station_id]


@dataclass(frozen=True)
class Observation:
    report_id: int
    device_id: int
    station_id: int
    report_type: str
    mode: str
    observed_at: datetime
    hint_schedule_id: int | None = None


@dataclass(frozen=True)
class SkipProneStop:
    station_id: int
    start: time
    end: time

    def covers(self, station_id: int, at: datetime) -> bool:
        if station_id != self.station_id:
            return False
        moment = at.timetz().replace(tzinfo=None)
        if self.start <= self.end:
            return self.start <= moment <= self.end
        return moment >= self.start or moment <= self.end


@dataclass(frozen=True)
class ReportMatch:
    schedule_id: int | None
    ambiguous: bool
    delay_minutes: int | None


@dataclass
class _Obs:
    report_id: int
    device_id: int
    stop_order: int
    delay: float
    observed_at: datetime
    rider: bool


@dataclass
class _Candidate:
    cost: float
    run: Run
    stops: list[RunStop]


@dataclass
class _Trajectory:
    device_id: int
    points: list[Observation]
    rider: bool
    schedule_id: int | None = None
    ambiguous: bool = False


@dataclass
class _MatchState:
    obs_by_run: dict[int, list[_Obs]] = field(default_factory=lambda: defaultdict(list))
    report_matches: dict[int, ReportMatch] = field(default_factory=dict)
    trajectories: list[_Trajectory] = field(default_factory=list)


def delay_minutes(observed: datetime, scheduled: datetime) -> float:
    return (observed - scheduled).total_seconds() / 60.0


def _cost(delay: float, *, early_penalty: bool = True) -> float:
    if delay >= 0:
        return delay
    return -delay * (EARLY_PENALTY if early_penalty else 1)


def _nearest_stop(run: Run, station_id: int, at: datetime, *, after_order: int = -1) -> RunStop | None:
    # 순환 노선은 같은 정류장이 두 번 나오므로 시간상 가장 가까운 정류장을 고른다.
    stops = [stop for stop in run.stops_at(station_id) if stop.stop_order > after_order]
    if not stops:
        return None
    return min(stops, key=lambda stop: abs((at - stop.scheduled).total_seconds()))


def _match_points(
    points: list[tuple[int, datetime]],
    runs: Iterable[Run],
    *,
    hint: int | None,
    allowed: Callable[[Run, list[RunStop]], bool] | None = None,
    min_delay: float = CANDIDATE_MIN_DELAY,
    max_delay: float = CANDIDATE_MAX_DELAY,
    early_penalty: bool = True,
) -> list[_Candidate]:
    candidates: list[_Candidate] = []
    for run in runs:
        stops: list[RunStop] = []
        total = 0.0
        previous_order = -1
        feasible = True
        for station_id, at in points:
            stop = _nearest_stop(run, station_id, at, after_order=previous_order)
            if stop is None:
                feasible = False
                break
            delay = delay_minutes(at, stop.scheduled)
            if not min_delay <= delay <= max_delay:
                feasible = False
                break
            total += _cost(delay, early_penalty=early_penalty)
            stops.append(stop)
            previous_order = stop.stop_order
        if not feasible or (allowed is not None and not allowed(run, stops)):
            continue
        if hint is not None and run.schedule_id == hint:
            total -= HINT_BONUS
        candidates.append(_Candidate(cost=total, run=run, stops=stops))
    candidates.sort(key=lambda candidate: (candidate.cost, candidate.run.schedule_id))
    return candidates


def _pick(candidates: list[_Candidate], *, margin: float = AMBIGUITY_MARGIN) -> tuple[_Candidate | None, bool]:
    if not candidates:
        return None, False
    if len(candidates) > 1 and candidates[1].cost - candidates[0].cost <= margin:
        return None, True
    return candidates[0], False


def _common_hint(observations: Iterable[Observation]) -> int | None:
    hints = Counter(obs.hint_schedule_id for obs in observations if obs.hint_schedule_id is not None)
    return hints.most_common(1)[0][0] if hints else None


def _median(values: list[float]) -> float:
    return float(statistics.median(values))


def _build_trajectories(arrivals: list[Observation], runs: list[Run]) -> list[_Trajectory]:
    """같은 기기의 도착 제보를 시간순으로 이어 붙인다. 공백이 길거나 순서가 맞지 않으면 끊는다."""
    by_device: dict[int, list[Observation]] = defaultdict(list)
    for obs in arrivals:
        by_device[obs.device_id].append(obs)

    trajectories: list[_Trajectory] = []
    for device_id, items in by_device.items():
        items.sort(key=lambda obs: obs.observed_at)
        current: list[Observation] = []
        for obs in items:
            if current:
                gap = obs.observed_at - current[-1].observed_at
                points = [(item.station_id, item.observed_at) for item in current + [obs]]
                if gap > TRAJECTORY_GAP or not _match_points(points, runs, hint=None):
                    trajectories.append(_make_trajectory(device_id, current))
                    current = []
            current.append(obs)
        if current:
            trajectories.append(_make_trajectory(device_id, current))
    return trajectories


def _make_trajectory(device_id: int, points: list[Observation]) -> _Trajectory:
    return _Trajectory(
        device_id=device_id,
        points=list(points),
        rider=any(point.mode == RIDING for point in points),
    )


def _match(observations: list[Observation], runs: list[Run]) -> _MatchState:
    """도착 관측을 회차에 붙인다. 탑승자 궤적을 먼저 붙이고, 기다리는 사람 제보는 버스 1대씩 묶어 붙인다."""
    state = _MatchState()
    # (회차, 정류장 순서) → 그 정류장에 붙은 버스 관측 시각들
    occupied: dict[tuple[int, int], list[datetime]] = defaultdict(list)

    arrivals = [obs for obs in observations if obs.report_type == ARRIVED]
    trajectories = _build_trajectories(arrivals, runs)
    state.trajectories = trajectories

    def same_bus(key: tuple[int, int], at: datetime) -> bool:
        return all(abs(delay_minutes(at, other)) <= EVENT_CLUSTER_MIN for other in occupied.get(key, []))

    def assign(run: Run, stop: RunStop, obs: Observation, rider: bool) -> None:
        delay = delay_minutes(obs.observed_at, stop.scheduled)
        state.obs_by_run[run.schedule_id].append(
            _Obs(
                report_id=obs.report_id,
                device_id=obs.device_id,
                stop_order=stop.stop_order,
                delay=delay,
                observed_at=obs.observed_at,
                rider=rider,
            )
        )
        occupied[(run.schedule_id, stop.stop_order)].append(obs.observed_at)
        state.report_matches[obs.report_id] = ReportMatch(run.schedule_id, False, round(delay))

    def mark(obs: Observation, *, ambiguous: bool) -> None:
        state.report_matches[obs.report_id] = ReportMatch(None, ambiguous, None)

    # 1) 탑승자 궤적: 궤적 전체를 한 회차에 맞춘다.
    for trajectory in sorted(
        (item for item in trajectories if item.rider), key=lambda item: item.points[0].observed_at
    ):
        points = [(obs.station_id, obs.observed_at) for obs in trajectory.points]

        def trajectory_allowed(run: Run, stops: list[RunStop], points=points) -> bool:
            return all(
                same_bus((run.schedule_id, stop.stop_order), at) for stop, (_, at) in zip(stops, points)
            )

        candidates = _match_points(
            points, runs, hint=_common_hint(trajectory.points), allowed=trajectory_allowed
        )
        best, ambiguous = _pick(candidates, margin=AMBIGUITY_MARGIN * len(points))
        if best is None:
            trajectory.ambiguous = ambiguous
            for obs in trajectory.points:
                mark(obs, ambiguous=ambiguous)
            continue
        trajectory.schedule_id = best.run.schedule_id
        for obs, stop in zip(trajectory.points, best.stops):
            assign(best.run, stop, obs, rider=True)

    # 2) 기다리는 사람: 정류장별로 몇 분 안의 제보를 버스 1대로 묶어 시간순으로 붙인다.
    waiting_points = [obs for item in trajectories if not item.rider for obs in item.points]
    clusters: list[list[Observation]] = []
    by_station: dict[int, list[Observation]] = defaultdict(list)
    for obs in waiting_points:
        by_station[obs.station_id].append(obs)
    for items in by_station.values():
        items.sort(key=lambda obs: obs.observed_at)
        current: list[Observation] = []
        for obs in items:
            if current and delay_minutes(obs.observed_at, current[-1].observed_at) > EVENT_CLUSTER_MIN:
                clusters.append(current)
                current = []
            current.append(obs)
        if current:
            clusters.append(current)

    run_by_id = {run.schedule_id: run for run in runs}
    # 버스는 서로 추월하지 않는다고 보고, 정류장마다 마지막으로 붙은 회차의 예정 시각을 기억한다.
    fifo_last: dict[int, datetime] = {}
    for cluster in sorted(clusters, key=lambda items: items[len(items) // 2].observed_at):
        station_id = cluster[0].station_id
        at = sorted(obs.observed_at for obs in cluster)[len(cluster) // 2]

        # 탑승자 궤적 등으로 이미 같은 버스가 붙어 있으면 그 회차를 뒷받침하는 제보로 본다.
        attached: tuple[Run, RunStop] | None = None
        closest = None
        for (schedule_id, stop_order), times in occupied.items():
            run = run_by_id.get(schedule_id)
            if run is None:
                continue
            stop = next((s for s in run.stops if s.stop_order == stop_order), None)
            if stop is None or stop.station_id != station_id:
                continue
            gap = min(abs(delay_minutes(at, other)) for other in times)
            if gap <= EVENT_CLUSTER_MIN and (closest is None or gap < closest):
                closest = gap
                attached = (run, stop)
        if attached is not None:
            for obs in cluster:
                assign(attached[0], attached[1], obs, rider=False)
            continue

        def event_allowed(run: Run, stops: list[RunStop], station_id=station_id) -> bool:
            stop = stops[0]
            if occupied.get((run.schedule_id, stop.stop_order)):
                return False
            last = fifo_last.get(station_id)
            return last is None or stop.scheduled >= last

        candidates = _match_points(
            [(station_id, at)], runs, hint=_common_hint(cluster), allowed=event_allowed
        )
        best, ambiguous = _pick(candidates)
        if best is None:
            for obs in cluster:
                mark(obs, ambiguous=ambiguous)
            continue
        stop = best.stops[0]
        fifo_last[station_id] = max(fifo_last.get(station_id, stop.scheduled), stop.scheduled)
        for obs in cluster:
            assign(best.run, stop, obs, rider=False)

    return state


@dataclass
class _Skip:
    report_id: int
    device_id: int
    schedule_id: int
    stop_order: int


@dataclass
class _NotYet:
    report_id: int
    device_id: int
    schedule_id: int
    stop: RunStop
    observed_at: datetime
    skip_prone: bool


def _confirmed_rider_runs(state: _MatchState) -> dict[int, set[int]]:
    """정류장 2곳 이상을 모호하지 않게 제보한 탑승자 궤적. 회차 → 기기 집합."""
    result: dict[int, set[int]] = defaultdict(set)
    for trajectory in state.trajectories:
        if trajectory.rider and trajectory.schedule_id is not None and len(trajectory.points) >= 2:
            result[trajectory.schedule_id].add(trajectory.device_id)
    return result


def _assign_skips(
    skips: list[Observation], runs: list[Run], state: _MatchState
) -> tuple[list[_Skip], dict[int, ReportMatch]]:
    run_by_id = {run.schedule_id: run for run in runs}
    results: list[_Skip] = []
    matches: dict[int, ReportMatch] = {}
    for obs in skips:
        run: Run | None = None
        # 같은 기기가 타고 있던 버스(궤적)가 있으면 그 회차를 따른다.
        for trajectory in state.trajectories:
            if trajectory.device_id != obs.device_id or trajectory.schedule_id is None:
                continue
            start = trajectory.points[0].observed_at
            end = trajectory.points[-1].observed_at + SKIP_TRAJECTORY_WINDOW
            if start - SKIP_TRAJECTORY_WINDOW <= obs.observed_at <= end:
                run = run_by_id.get(trajectory.schedule_id)
                break
        ambiguous = False
        if run is None and obs.hint_schedule_id in run_by_id:
            hinted = run_by_id[obs.hint_schedule_id]
            stop = _nearest_stop(hinted, obs.station_id, obs.observed_at)
            if stop is not None and SKIP_MIN_DELAY <= delay_minutes(obs.observed_at, stop.scheduled) <= CANDIDATE_MAX_DELAY:
                run = hinted
        if run is None:
            candidates = _match_points(
                [(obs.station_id, obs.observed_at)],
                runs,
                hint=None,
                min_delay=SKIP_MIN_DELAY,
                early_penalty=False,
            )
            best, ambiguous = _pick(candidates)
            run = best.run if best else None
        stop = _nearest_stop(run, obs.station_id, obs.observed_at) if run else None
        if run is None or stop is None:
            matches[obs.report_id] = ReportMatch(None, ambiguous, None)
            continue
        results.append(_Skip(obs.report_id, obs.device_id, run.schedule_id, stop.stop_order))
        matches[obs.report_id] = ReportMatch(run.schedule_id, False, None)
    return results, matches


def _assign_not_yets(
    not_yets: list[Observation],
    runs: list[Run],
    state: _MatchState,
    skips: list[_Skip],
    skip_prone: list[SkipProneStop],
) -> list[_NotYet]:
    skipped = {(skip.schedule_id, skip.stop_order) for skip in skips}
    results: list[_NotYet] = []
    for obs in not_yets:
        for run in runs:
            # 제보 시각 기준 최근 20분 안에 예정 시각이 지난 정류장
            stops = [
                stop
                for stop in run.stops_at(obs.station_id)
                if obs.observed_at - NOT_YET_WINDOW <= stop.scheduled < obs.observed_at
            ]
            if not stops:
                continue
            stop = max(stops, key=lambda item: item.scheduled)
            # 그 정류장이나 뒤 정류장에 버스가 왔다는 제보가 있으면 이미 지나간 회차다.
            if any(item.stop_order >= stop.stop_order for item in state.obs_by_run.get(run.schedule_id, [])):
                continue
            if (run.schedule_id, stop.stop_order) in skipped:
                continue
            results.append(
                _NotYet(
                    report_id=obs.report_id,
                    device_id=obs.device_id,
                    schedule_id=run.schedule_id,
                    stop=stop,
                    observed_at=obs.observed_at,
                    skip_prone=any(item.covers(obs.station_id, obs.observed_at) for item in skip_prone),
                )
            )
    return results


def _gap_to_neighbors(runs: list[Run], schedule_id: int, stop: RunStop) -> timedelta:
    others = [
        other.scheduled
        for run in runs
        if run.schedule_id != schedule_id
        for other in run.stops_at(stop.station_id)
    ]
    if not others:
        return timedelta.max
    return min(abs(other - stop.scheduled) for other in others)


def _suspected_cancellations(
    runs: list[Run],
    state: _MatchState,
    skips: list[_Skip],
    not_yets: list[_NotYet],
    *,
    normal_ids: set[int],
    min_reporters: int,
    now: datetime,
) -> dict[int, int]:
    """결행 의심 회차 → 미도착 제보 기기 수."""
    with_skip = {skip.schedule_id for skip in skips}
    by_run: dict[int, list[_NotYet]] = defaultdict(list)
    for item in not_yets:
        if not item.skip_prone:
            by_run[item.schedule_id].append(item)

    suspected: dict[int, int] = {}
    for run in runs:
        rid = run.schedule_id
        if rid in normal_ids or state.obs_by_run.get(rid) or rid in with_skip:
            continue
        items = by_run.get(rid, [])
        devices = {item.device_id for item in items}
        if len(devices) < min_reporters:
            continue
        if any(
            now >= item.stop.scheduled + CANCEL_GRACE
            and _gap_to_neighbors(runs, rid, item.stop) >= CANCEL_MIN_GAP
            for item in items
        ):
            suspected[rid] = len(devices)
    return suspected


@dataclass
class RouteDelayResult:
    items: list[dict]
    report_matches: dict[int, ReportMatch]


def compute_route_delays(
    runs: list[Run],
    observations: list[Observation],
    *,
    now: datetime,
    min_reporters: int,
    overrides: dict[int, str] | None = None,
    skip_prone: list[SkipProneStop] | None = None,
) -> RouteDelayResult:
    """한 노선의 하루치 제보로 회차별 상태를 만든다. observations에는 숨김·차단 제보를 넣지 않는다."""
    overrides = overrides or {}
    skip_prone = skip_prone or []
    min_reporters = max(1, int(min_reporters))
    cancelled_ids = {rid for rid, status in overrides.items() if status == OVERRIDE_CANCELLED}
    normal_ids = {rid for rid, status in overrides.items() if status == OVERRIDE_NORMAL}

    active_runs = [run for run in runs if run.schedule_id not in cancelled_ids]
    skip_obs = [obs for obs in observations if obs.report_type == PASSED_BY and obs.mode == RIDING]
    not_yet_obs = [obs for obs in observations if obs.report_type == NOT_YET]

    def evaluate(candidate_runs: list[Run]):
        state = _match(observations, candidate_runs)
        skips, skip_matches = _assign_skips(skip_obs, candidate_runs, state)
        not_yets = _assign_not_yets(not_yet_obs, candidate_runs, state, skips, skip_prone)
        return state, skips, skip_matches, not_yets

    # 1차: 관리자가 결행 처리한 회차만 빼고 맞춘 뒤 결행 의심을 판정한다.
    state, skips, skip_matches, not_yets = evaluate(active_runs)
    suspected = _suspected_cancellations(
        active_runs, state, skips, not_yets, normal_ids=normal_ids, min_reporters=min_reporters, now=now
    )
    # 2차: 결행 의심 회차를 빼고 다시 맞춰, 다음 회차 버스가 결행 회차에 잘못 붙지 않게 한다.
    if suspected:
        state, skips, skip_matches, not_yets = evaluate(
            [run for run in active_runs if run.schedule_id not in suspected]
        )

    confirmed_riders = _confirmed_rider_runs(state)
    skips_by_run: dict[int, list[_Skip]] = defaultdict(list)
    for skip in skips:
        skips_by_run[skip.schedule_id].append(skip)
    not_yets_by_run: dict[int, list[_NotYet]] = defaultdict(list)
    for item in not_yets:
        not_yets_by_run[item.schedule_id].append(item)

    items: list[dict] = []
    for run in runs:
        rid = run.schedule_id
        item = _build_item(
            run,
            observations=state.obs_by_run.get(rid, []),
            skips=skips_by_run.get(rid, []),
            not_yets=not_yets_by_run.get(rid, []),
            confirmed_rider_devices=confirmed_riders.get(rid, set()),
            min_reporters=min_reporters,
            now=now,
            cancelled=rid in cancelled_ids,
            suspected_count=suspected.get(rid),
        )
        if item is not None:
            items.append(item)

    report_matches = dict(state.report_matches)
    report_matches.update(skip_matches)
    for item in not_yets:
        report_matches.setdefault(item.report_id, ReportMatch(item.schedule_id, False, None))
    for obs in not_yet_obs:
        report_matches.setdefault(obs.report_id, ReportMatch(None, False, None))
    return RouteDelayResult(items=items, report_matches=report_matches)


def _build_item(
    run: Run,
    *,
    observations: list[_Obs],
    skips: list[_Skip],
    not_yets: list[_NotYet],
    confirmed_rider_devices: set[int],
    min_reporters: int,
    now: datetime,
    cancelled: bool,
    suspected_count: int | None,
) -> dict | None:
    delay: int | None = None
    as_of: datetime | None = None
    confirmed = False
    stop_delays: list[dict] = []
    reporter_count = len({obs.device_id for obs in observations})

    if observations:
        by_stop: dict[int, list[_Obs]] = defaultdict(list)
        for obs in observations:
            by_stop[obs.stop_order].append(obs)
        # 탑승자 값이 있으면 탑승자 값을 우선한다.
        stop_values: dict[int, float] = {}
        for stop_order, items in by_stop.items():
            riders = [obs.delay for obs in items if obs.rider]
            stop_values[stop_order] = _median(riders or [obs.delay for obs in items])
        anchor = max(stop_values)
        anchor_value = stop_values[anchor]
        delay = round(anchor_value)
        as_of = max(obs.observed_at for obs in by_stop[anchor])

        first = min(stop_values)
        for stop in run.stops:
            if stop.stop_order < first:
                continue
            source = max(order for order in stop_values if order <= stop.stop_order)
            stop_delays.append({"stop_order": stop.stop_order, "delay_minutes": round(stop_values[source])})

        supporters = {
            obs.device_id for obs in observations if abs(obs.delay - anchor_value) <= AGREE_TOLERANCE_MIN
        }
        confirmed = bool(confirmed_rider_devices) or len(supporters) >= min_reporters

    skipped_stops: list[dict] = []
    by_skip_stop: dict[int, set[int]] = defaultdict(set)
    for skip in skips:
        by_skip_stop[skip.stop_order].add(skip.device_id)
    for stop_order in sorted(by_skip_stop):
        devices = by_skip_stop[stop_order]
        skipped_stops.append(
            {
                "stop_order": stop_order,
                "count": len(devices),
                "confirmed": len(devices) >= min_reporters or bool(devices & confirmed_rider_devices),
            }
        )

    active_not_yets = [item for item in not_yets if item.observed_at >= now - NOT_YET_WINDOW]
    not_yet = None
    if active_not_yets:
        by_not_yet_stop: dict[int, list[_NotYet]] = defaultdict(list)
        for item in active_not_yets:
            by_not_yet_stop[item.stop.stop_order].append(item)
        not_yet = {
            "count": len({item.device_id for item in active_not_yets}),
            "as_of": max(item.observed_at for item in active_not_yets),
            # 정류장 S에 아직 안 왔다는 제보는 S와 그 뒤 정류장에만 뜻이 있다.
            # 앱이 보고 있는 정류장에 맞는 제보를 고를 수 있게 정류장별로 나눠 준다.
            "stops": [
                {
                    "stop_order": stop_order,
                    "count": len({item.device_id for item in items}),
                    "as_of": max(item.observed_at for item in items),
                    "skip_possible": any(item.skip_prone for item in items),
                }
                for stop_order, items in sorted(by_not_yet_stop.items())
            ],
        }
    skip_possible = any(item.skip_prone for item in active_not_yets)

    if cancelled:
        status = "cancelled"
    elif suspected_count is not None:
        status = "suspected_cancelled"
    elif delay is not None and delay >= MIN_DISPLAY_DELAY_MIN:
        status = "delayed"
    elif not_yet is not None:
        status = "not_yet"
    elif skipped_stops:
        status = "skipped"
    else:
        return None

    return {
        "schedule_id": run.schedule_id,
        "route_id": run.route_id,
        "status": status,
        "delay_minutes": delay,
        "as_of": as_of,
        "confirmed": confirmed,
        "reporter_count": reporter_count,
        "stop_delays": stop_delays,
        "not_yet": not_yet,
        "cancel_reporter_count": suspected_count or 0,
        "skipped_stops": skipped_stops,
        "skip_possible": skip_possible,
    }
