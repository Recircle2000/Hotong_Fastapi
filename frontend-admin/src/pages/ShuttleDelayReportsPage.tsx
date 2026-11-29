import { useCallback, useEffect, useMemo, useState } from "react";

import { AdminShell } from "../components/AdminShell";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { ApiError, getAdminAppSettings, getAdminShuttleStations } from "../lib/api";
import {
  blockAdminShuttleDevice,
  getAdminShuttleDelayReports,
  getAdminShuttleRuns,
  getShuttleRouteOptions,
  setAdminShuttleDelayReportHidden,
  setAdminShuttleRunOverride,
  unblockAdminShuttleDevice,
  updateShuttleDelaySettings,
} from "../lib/shuttleDelayApi";
import type {
  AdminShuttleDelayReport,
  AdminShuttleRun,
  ShuttleRouteOption,
  ShuttleRunDelayStatus,
  ShuttleRunOverrideStatus,
} from "../lib/shuttleDelayTypes";
import type { AdminAppSettings, AdminShuttleSkipProneStop, AdminShuttleStation } from "../lib/types";
import { useToast } from "../toast/ToastProvider";

function errorMessage(reason: unknown, fallback: string) {
  return reason instanceof ApiError ? reason.message : fallback;
}

function todayKst() {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul" }).format(new Date());
}

function formatTime(value: string) {
  return new Date(value).toLocaleTimeString("ko-KR", { timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit" });
}

const statusLabels: Record<ShuttleRunDelayStatus, { label: string; className: string }> = {
  cancelled: { label: "결행(확정)", className: "bg-rose-50 text-rose-700" },
  suspected_cancelled: { label: "결행 의심", className: "bg-amber-50 text-amber-700" },
  delayed: { label: "지연", className: "bg-rose-50 text-rose-700" },
  not_yet: { label: "미도착 제보", className: "bg-slate-100 text-slate-600" },
  skipped: { label: "만차 직행", className: "bg-blue-50 text-blue-700" },
};

const reportLabels: Record<string, string> = {
  "ARRIVED:WAITING": "도착(대기)",
  "ARRIVED:RIDING": "통과(탑승)",
  "NOT_YET:WAITING": "아직 안 옴",
  "NOT_YET:RIDING": "출발 안 함(탑승)",
  "PASSED_BY:RIDING": "다음 정류장 직행(탑승)",
};

function SettingsCard({
  settings,
  routes,
  stations,
  onSaved,
}: {
  settings: AdminAppSettings;
  routes: ShuttleRouteOption[];
  stations: AdminShuttleStation[];
  onSaved: (next: AdminAppSettings) => void;
}) {
  const { showToast } = useToast();
  const [saving, setSaving] = useState(false);
  const [minReporters, setMinReporters] = useState(String(settings.shuttle_delay_min_reporters));
  const [draft, setDraft] = useState<AdminShuttleSkipProneStop>({ route_id: 0, station_id: 0, start: "07:30", end: "09:30" });
  const enabled = settings.shuttle_delay_report_enabled;
  const routeName = (id: number) => routes.find((route) => route.id === id)?.route_name ?? `노선 ${id}`;
  const stationName = (id: number) => stations.find((station) => station.id === id)?.name ?? `정류장 ${id}`;

  async function save(payload: Parameters<typeof updateShuttleDelaySettings>[0], done: string) {
    setSaving(true);
    try {
      onSaved(await updateShuttleDelaySettings(payload));
      showToast(done, "success");
    } catch (reason) {
      showToast(errorMessage(reason, "설정을 저장하지 못했습니다."), "error");
    } finally {
      setSaving(false);
    }
  }

  function toggle() {
    const message = enabled
      ? "셔틀 지연 제보를 끌까요? 앱에서 제보 버튼과 지연 표시가 사라집니다."
      : "셔틀 지연 제보를 켤까요? 로컬과 운영이 같은 DB라 운영 앱에도 바로 켜집니다.";
    if (!window.confirm(message)) return;
    void save({ shuttle_delay_report_enabled: !enabled }, enabled ? "지연 제보를 껐습니다." : "지연 제보를 켰습니다.");
  }

  function addSkipProne() {
    if (!draft.route_id || !draft.station_id) {
      showToast("노선과 정류장을 고르세요.", "error");
      return;
    }
    void save(
      { shuttle_skip_prone_stops: [...settings.shuttle_skip_prone_stops, draft] },
      "직행 가능 정류장을 추가했습니다.",
    );
  }

  function removeSkipProne(index: number) {
    void save(
      { shuttle_skip_prone_stops: settings.shuttle_skip_prone_stops.filter((_, i) => i !== index) },
      "직행 가능 정류장을 지웠습니다.",
    );
  }

  return (
    <section className="mb-6 space-y-5 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-base font-semibold text-slate-900">지연 제보 운영</h2>
            <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${enabled ? "bg-emerald-50 text-emerald-700" : "bg-slate-100 text-slate-600"}`}>
              {enabled ? "운영 중" : "중지됨"}
            </span>
          </div>
          <p className="mt-1 text-sm text-slate-500">끄면 앱에서 제보 버튼과 지연 표시가 사라집니다. 앱 1.3.0에는 영향이 없습니다.</p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label="셔틀 지연 제보 운영"
          disabled={saving}
          onClick={toggle}
          className={`relative inline-flex h-7 w-12 shrink-0 items-center rounded-full transition-colors disabled:opacity-50 ${enabled ? "bg-emerald-500" : "bg-slate-300"}`}
        >
          <span className={`inline-block h-5 w-5 rounded-full bg-white shadow transition-transform ${enabled ? "translate-x-6" : "translate-x-1"}`} />
        </button>
      </div>

      <div className="flex flex-wrap items-end gap-3 border-t border-slate-100 pt-4">
        <label className="text-sm text-slate-700">확정 기준 인원
          <input
            type="number"
            min={1}
            max={10}
            value={minReporters}
            onChange={(e) => setMinReporters(e.target.value)}
            className="mt-1 block w-24 rounded-lg border border-slate-300 px-3 py-2"
          />
        </label>
        <button
          type="button"
          disabled={saving || Number(minReporters) === settings.shuttle_delay_min_reporters}
          onClick={() => void save({ shuttle_delay_min_reporters: Number(minReporters) }, "확정 기준을 바꿨습니다.")}
          className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white disabled:bg-blue-300"
        >
          저장
        </button>
        <p className="text-xs text-slate-500">서로 다른 제보자가 이 인원 이상 비슷한 지연(±3분)을 말하면 시간표를 보정합니다. 탑승자가 정류장 2곳 이상을 제보하면 혼자서도 확정됩니다.</p>
      </div>

      <div className="border-t border-slate-100 pt-4">
        <h3 className="text-sm font-semibold text-slate-900">직행 가능 정류장</h3>
        <p className="mt-1 text-xs text-slate-500">만차로 이 정류장을 건너뛰는 일이 잦은 시간대. 여기서 들어온 "아직 안 왔어요"는 결행 의심에 쓰지 않고 "직행했을 수 있어요"로 보여 줍니다.</p>
        <ul className="mt-3 space-y-2">
          {settings.shuttle_skip_prone_stops.map((stop, index) => (
            <li key={`${stop.route_id}-${stop.station_id}-${stop.start}-${index}`} className="flex items-center justify-between rounded-lg bg-slate-50 px-3 py-2 text-sm">
              <span>{routeName(stop.route_id)} · {stationName(stop.station_id)} · {stop.start}~{stop.end}</span>
              <button type="button" disabled={saving} onClick={() => removeSkipProne(index)} className="text-xs font-semibold text-rose-600">삭제</button>
            </li>
          ))}
          {settings.shuttle_skip_prone_stops.length === 0 ? <li className="text-sm text-slate-400">없음</li> : null}
        </ul>
        <div className="mt-3 flex flex-wrap items-end gap-2">
          <select value={draft.route_id} onChange={(e) => setDraft({ ...draft, route_id: Number(e.target.value) })} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">
            <option value={0}>노선</option>
            {routes.map((route) => <option key={route.id} value={route.id}>{route.route_name}</option>)}
          </select>
          <select value={draft.station_id} onChange={(e) => setDraft({ ...draft, station_id: Number(e.target.value) })} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">
            <option value={0}>정류장</option>
            {stations.map((station) => <option key={station.id} value={station.id}>{station.name}</option>)}
          </select>
          <input type="time" value={draft.start} onChange={(e) => setDraft({ ...draft, start: e.target.value })} className="rounded-lg border border-slate-300 px-3 py-2 text-sm" />
          <span className="pb-2 text-sm text-slate-500">~</span>
          <input type="time" value={draft.end} onChange={(e) => setDraft({ ...draft, end: e.target.value })} className="rounded-lg border border-slate-300 px-3 py-2 text-sm" />
          <button type="button" disabled={saving} onClick={addSkipProne} className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-semibold text-slate-700">추가</button>
        </div>
      </div>
    </section>
  );
}

function RunsTable({ date, runs, onChanged }: { date: string; runs: AdminShuttleRun[]; onChanged: (runs: AdminShuttleRun[]) => void }) {
  const { showToast } = useToast();
  const [onlyReported, setOnlyReported] = useState(true);
  const visible = useMemo(
    () => (onlyReported ? runs.filter((run) => run.status || run.override_status) : runs),
    [onlyReported, runs],
  );

  async function override(run: AdminShuttleRun, status: ShuttleRunOverrideStatus | null) {
    let note: string | null = null;
    if (status === "CANCELLED") {
      const input = window.prompt(`${run.route_name} ${run.start_time} 회차를 결행으로 확정할까요? 메모(선택)`, run.override_note ?? "");
      if (input === null) return;
      note = input.trim() || null;
    }
    try {
      onChanged(await setAdminShuttleRunOverride(run.schedule_id, date, status, note));
      showToast("회차 상태를 바꿨습니다.", "success");
    } catch (reason) {
      showToast(errorMessage(reason, "회차 상태를 바꾸지 못했습니다."), "error");
    }
  }

  return (
    <section className="mb-6 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
      <div className="flex items-center justify-between">
        <h2 className="text-base font-semibold text-slate-900">회차 상태</h2>
        <label className="flex items-center gap-2 text-sm text-slate-600">
          <input type="checkbox" checked={onlyReported} onChange={(e) => setOnlyReported(e.target.checked)} />
          제보·확정 있는 회차만
        </label>
      </div>
      <div className="mt-3 overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead className="text-xs text-slate-500">
            <tr>
              <th className="py-2 pr-3">노선</th>
              <th className="py-2 pr-3">회차</th>
              <th className="py-2 pr-3">상태</th>
              <th className="py-2 pr-3">제보</th>
              <th className="py-2">관리자 확정</th>
            </tr>
          </thead>
          <tbody>
            {visible.map((run) => {
              const status = run.status ? statusLabels[run.status] : null;
              return (
                <tr key={run.schedule_id} className={`border-t border-slate-100 ${run.status === "suspected_cancelled" ? "bg-amber-50/50" : ""}`}>
                  <td className="py-2 pr-3">{run.route_name}</td>
                  <td className="py-2 pr-3 tabular-nums">{run.start_time}~{run.end_time}</td>
                  <td className="py-2 pr-3">
                    {status ? <span className={`rounded-full px-2 py-0.5 text-xs font-semibold ${status.className}`}>{status.label}</span> : <span className="text-slate-400">-</span>}
                    {run.delay_minutes !== null ? <span className="ml-2 text-xs text-slate-600">{run.delay_minutes}분{run.confirmed ? " · 확정" : ""}</span> : null}
                  </td>
                  <td className="py-2 pr-3 text-xs text-slate-600">
                    지연 {run.reporter_count} · 미도착 {run.not_yet_count}
                    {run.cancel_reporter_count ? ` · 결행 ${run.cancel_reporter_count}` : ""}
                    {run.skipped_stops.length ? ` · 직행 ${run.skipped_stops.map((stop) => `${stop.stop_order}번째`).join(", ")}` : ""}
                  </td>
                  <td className="py-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {run.override_status ? (
                        <span className="text-xs font-semibold text-slate-700">{run.override_status === "CANCELLED" ? "결행" : "정상"}{run.override_note ? ` (${run.override_note})` : ""}</span>
                      ) : null}
                      <button type="button" onClick={() => void override(run, "CANCELLED")} className="rounded-md border border-rose-200 px-2 py-1 text-xs text-rose-700">결행</button>
                      <button type="button" onClick={() => void override(run, "NORMAL")} className="rounded-md border border-slate-200 px-2 py-1 text-xs text-slate-700">정상</button>
                      {run.override_status ? (
                        <button type="button" onClick={() => void override(run, null)} className="rounded-md px-2 py-1 text-xs text-slate-500">해제</button>
                      ) : null}
                    </div>
                  </td>
                </tr>
              );
            })}
            {visible.length === 0 ? (
              <tr><td colSpan={5} className="py-6 text-center text-slate-400">표시할 회차가 없습니다.</td></tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function ReportsTable({ reports, onReload }: { reports: AdminShuttleDelayReport[]; onReload: () => Promise<void> }) {
  const { showToast } = useToast();

  async function run(action: () => Promise<void>, done: string) {
    try {
      await action();
      showToast(done, "success");
      await onReload();
    } catch (reason) {
      showToast(errorMessage(reason, "처리하지 못했습니다."), "error");
    }
  }

  function block(report: AdminShuttleDelayReport) {
    if (report.device_blocked) {
      void run(() => unblockAdminShuttleDevice(report.device_id), "기기 차단을 풀었습니다.");
      return;
    }
    const reason = window.prompt(`기기 ${report.device_label}의 제보를 차단할까요? 사유(선택)`);
    if (reason === null) return;
    void run(() => blockAdminShuttleDevice(report.device_id, reason.trim() || null), "기기를 차단했습니다.");
  }

  return (
    <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
      <h2 className="text-base font-semibold text-slate-900">제보 목록</h2>
      <div className="mt-3 overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead className="text-xs text-slate-500">
            <tr>
              <th className="py-2 pr-3">시각</th>
              <th className="py-2 pr-3">노선 · 정류장</th>
              <th className="py-2 pr-3">제보</th>
              <th className="py-2 pr-3">매칭</th>
              <th className="py-2 pr-3">기기</th>
              <th className="py-2">관리</th>
            </tr>
          </thead>
          <tbody>
            {reports.map((report) => (
              <tr key={report.id} className={`border-t border-slate-100 ${report.is_hidden ? "text-slate-400" : ""}`}>
                <td className="py-2 pr-3 tabular-nums">{formatTime(report.observed_at)}</td>
                <td className="py-2 pr-3">{report.route_name} · {report.station_name}</td>
                <td className="py-2 pr-3">
                  {reportLabels[`${report.report_type}:${report.mode}`] ?? report.report_type}
                  {report.waited_minutes !== null ? (
                    <span className="ml-1 text-xs text-slate-500">{report.waited_minutes}분째</span>
                  ) : null}
                  {report.is_full ? (
                    <span className="ml-1 rounded bg-blue-50 px-1.5 py-0.5 text-xs text-blue-700">만차</span>
                  ) : null}
                </td>
                <td className="py-2 pr-3 text-xs">
                  {report.ambiguous ? <span className="rounded bg-amber-50 px-1.5 py-0.5 text-amber-700">모호</span> : null}
                  {report.matched_start_time ? `${report.matched_start_time} 회차` : report.ambiguous ? "" : "-"}
                  {report.delay_minutes !== null ? (
                    <span className={report.delay_minutes < 0 ? "ml-1 text-blue-600" : "ml-1"}>
                      {report.delay_minutes < 0 ? `${-report.delay_minutes}분 일찍` : `+${report.delay_minutes}분`}
                    </span>
                  ) : null}
                </td>
                <td className="py-2 pr-3 font-mono text-xs">
                  {report.device_label}
                  {report.device_blocked ? <span className="ml-1 rounded bg-rose-50 px-1 text-rose-700">차단</span> : null}
                </td>
                <td className="py-2">
                  <div className="flex gap-1.5">
                    <button
                      type="button"
                      onClick={() => void run(() => setAdminShuttleDelayReportHidden(report.id, !report.is_hidden), report.is_hidden ? "다시 반영합니다." : "숨겼습니다.")}
                      className="rounded-md border border-slate-200 px-2 py-1 text-xs"
                    >
                      {report.is_hidden ? "숨김 해제" : "숨김"}
                    </button>
                    <button type="button" onClick={() => block(report)} className="rounded-md border border-rose-200 px-2 py-1 text-xs text-rose-700">
                      {report.device_blocked ? "차단 해제" : "기기 차단"}
                    </button>
                  </div>
                </td>
              </tr>
            ))}
            {reports.length === 0 ? (
              <tr><td colSpan={6} className="py-6 text-center text-slate-400">제보가 없습니다.</td></tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function ShuttleDelayReportsPage() {
  useDocumentTitle("셔틀 지연 제보");
  const [date, setDate] = useState(todayKst);
  const [settings, setSettings] = useState<AdminAppSettings | null>(null);
  const [routes, setRoutes] = useState<ShuttleRouteOption[]>([]);
  const [stations, setStations] = useState<AdminShuttleStation[]>([]);
  const [runs, setRuns] = useState<AdminShuttleRun[]>([]);
  const [reports, setReports] = useState<AdminShuttleDelayReport[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    Promise.all([getAdminAppSettings(), getShuttleRouteOptions(), getAdminShuttleStations()])
      .then(([nextSettings, nextRoutes, nextStations]) => {
        setSettings(nextSettings);
        setRoutes(nextRoutes);
        setStations(nextStations);
      })
      .catch((reason) => setError(errorMessage(reason, "설정을 불러오지 못했습니다.")));
  }, []);

  const loadDay = useCallback(async () => {
    setLoading(true);
    try {
      const [nextRuns, nextReports] = await Promise.all([getAdminShuttleRuns(date), getAdminShuttleDelayReports(date)]);
      setRuns(nextRuns);
      setReports(nextReports.items);
      setError(null);
    } catch (reason) {
      setError(errorMessage(reason, "제보를 불러오지 못했습니다."));
    } finally {
      setLoading(false);
    }
  }, [date]);

  useEffect(() => {
    void loadDay();
  }, [loadDay]);

  return (
    <AdminShell
      title="셔틀 지연 제보"
      description="이용자 익명 제보로 계산한 회차별 지연·결행·만차 직행 상태를 보고, 결행을 확정하거나 잘못된 제보를 숨깁니다."
      actions={
        <div className="flex items-center gap-2">
          <input type="date" value={date} onChange={(e) => setDate(e.target.value)} className="rounded-lg border border-slate-300 px-3 py-2 text-sm" />
          <button type="button" onClick={() => void loadDay()} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">새로고침</button>
        </div>
      }
    >
      {error ? <p className="mb-4 rounded-lg bg-rose-50 px-4 py-3 text-sm text-rose-700">{error}</p> : null}
      {settings ? <SettingsCard settings={settings} routes={routes} stations={stations} onSaved={setSettings} /> : null}
      {loading ? <p className="text-sm text-slate-500">불러오는 중...</p> : (
        <>
          <RunsTable date={date} runs={runs} onChanged={setRuns} />
          <ReportsTable reports={reports} onReload={loadDay} />
        </>
      )}
    </AdminShell>
  );
}
