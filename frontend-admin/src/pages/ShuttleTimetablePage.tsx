import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { useAuth } from "../auth/AuthProvider";
import { AdminPanel } from "../components/AdminPanel";
import { AdminShell } from "../components/AdminShell";
import { DangerConfirmModal } from "../components/DangerConfirmModal";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { ApiError, getAdminShuttleTimetable } from "../lib/api";
import { getShuttleRoutes, getShuttleScheduleTypes, getShuttleStations } from "../lib/shuttleApi";
import { clearShuttleTimetable } from "../lib/shuttleTimetableApi";
import { downloadTimetableCsv } from "../lib/shuttleTimetableCsv";
import type {
  ShuttleRoute,
  ShuttleScheduleType,
  ShuttleStation,
  ShuttleTimetableSection,
} from "../lib/shuttleTypes";
import { useToast } from "../toast/ToastProvider";
import { ScheduleTypeDeleteModal } from "./ScheduleTypeDeleteModal";
import { ShuttleCsvImport } from "./ShuttleCsvImport";
import { ShuttlePasteImport } from "./ShuttlePasteImport";
import { TimetableRouteEditor } from "./TimetableRouteEditor";

const PAGE_PATH = "/shuttle";

const TOOL_BUTTON =
  "rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50";
const DANGER_BUTTON =
  "rounded-lg border border-rose-200 bg-rose-50 px-3 py-1.5 text-xs font-medium text-rose-700 transition hover:bg-rose-100 disabled:cursor-not-allowed disabled:opacity-50";

type ClearTarget = {
  section: ShuttleTimetableSection;
  routeId?: number;
};

type ImportReferences = {
  routes: ShuttleRoute[];
  stations: ShuttleStation[];
  scheduleTypes: ShuttleScheduleType[];
};

export function ShuttleTimetablePage() {
  const navigate = useNavigate();
  const { logout } = useAuth();
  const { showToast } = useToast();
  const [searchParams] = useSearchParams();
  const focusType = searchParams.get("type");
  useDocumentTitle("셔틀 시간표 관리");

  const [sections, setSections] = useState<ShuttleTimetableSection[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isImportOpen, setIsImportOpen] = useState(false);
  const [references, setReferences] = useState<ImportReferences | null>(null);
  const [clearTarget, setClearTarget] = useState<ClearTarget | null>(null);
  const [isClearing, setIsClearing] = useState(false);
  const [deleteTypeCode, setDeleteTypeCode] = useState<string | null>(null);
  // 한 번에 노선 표 하나만 편집한다. "{유형}:{노선}"
  const [editingKey, setEditingKey] = useState<string | null>(null);

  const totals = useMemo(
    () => ({
      routeCount: sections.reduce((sum, section) => sum + section.route_count, 0),
      scheduleCount: sections.reduce((sum, section) => sum + section.schedule_count, 0),
    }),
    [sections],
  );

  const handleError = useCallback(
    async (caught: unknown, fallbackMessage: string) => {
      if (caught instanceof ApiError && caught.status === 401) {
        await logout();
        navigate("/login", { replace: true, state: { from: PAGE_PATH } });
        return;
      }
      showToast(
        caught instanceof ApiError || caught instanceof Error ? caught.message : fallbackMessage,
        "error",
      );
    },
    [logout, navigate, showToast],
  );

  const loadTimetable = useCallback(async () => {
    setError(null);
    try {
      const next = await getAdminShuttleTimetable();
      setSections(next);
      return next;
    } catch (loadError) {
      if (loadError instanceof ApiError && loadError.status === 401) {
        await handleError(loadError, "");
        return null;
      }
      setError(
        loadError instanceof ApiError ? loadError.message : "전체 시간표를 불러오지 못했습니다.",
      );
      return null;
    } finally {
      setIsLoading(false);
    }
  }, [handleError]);

  useEffect(() => {
    void loadTimetable();
  }, [loadTimetable]);

  // 일정 유형 화면에서 "/shuttle?type=코드"로 넘어오면 그 유형 표로 내려간다.
  useEffect(() => {
    if (isLoading || !focusType) return;
    const target = sections.find((section) => section.schedule_type === focusType);
    if (target) {
      window.setTimeout(() => {
        document.getElementById(target.anchor_id)?.scrollIntoView({ behavior: "smooth" });
      }, 50);
    }
  }, [isLoading, focusType]);

  async function loadReferences() {
    try {
      const [routes, stations, scheduleTypes] = await Promise.all([
        getShuttleRoutes(),
        getShuttleStations(),
        getShuttleScheduleTypes(),
      ]);
      setReferences({ routes, stations, scheduleTypes });
    } catch (loadError) {
      await handleError(loadError, "노선·정류장 정보를 불러오지 못했습니다.");
    }
  }

  function startEditing(scheduleType: string, routeId: number) {
    setEditingKey(`${scheduleType}:${routeId}`);
    if (!references) {
      void loadReferences();
    }
  }

  function toggleImport() {
    setIsImportOpen((open) => !open);
    if (!references) {
      void loadReferences();
    }
  }

  async function showImportedType(scheduleType: string) {
    const next = await loadTimetable();
    const target = next?.find((section) => section.schedule_type === scheduleType);
    if (target) {
      window.setTimeout(() => {
        document.getElementById(target.anchor_id)?.scrollIntoView({ behavior: "smooth" });
      }, 50);
    }
  }

  async function confirmClear() {
    if (!clearTarget) return;
    const { section, routeId } = clearTarget;
    setIsClearing(true);
    try {
      const result = await clearShuttleTimetable(section.schedule_type, routeId);
      showToast(`회차 ${result.deleted_schedule_count}개를 삭제했습니다.`, "success");
      setClearTarget(null);
      await loadTimetable();
    } catch (clearError) {
      await handleError(clearError, "시간표 삭제에 실패했습니다.");
    } finally {
      setIsClearing(false);
    }
  }

  function getScheduleTypeLabel(code: string) {
    const match = references?.scheduleTypes.find((item) => item.schedule_type === code);
    if (!match) return code;
    return `${match.schedule_type_name}${match.is_activate ? "" : " (비활성화)"}`;
  }

  const clearRoute = clearTarget?.routeId
    ? clearTarget.section.routes.find((route) => route.route_id === clearTarget.routeId)
    : undefined;
  const clearCount = clearRoute?.schedule_count ?? clearTarget?.section.schedule_count ?? 0;

  return (
    <AdminShell
      title="셔틀 시간표 관리"
      description="일정 유형별로 모든 노선의 시간표를 보고 표에서 바로 고칩니다. 가져오기·내보내기·삭제도 여기서 합니다."
      actions={
        <button
          type="button"
          onClick={toggleImport}
          className="rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-blue-700"
          aria-expanded={isImportOpen}
        >
          {isImportOpen ? "가져오기 닫기" : "시간표 가져오기"}
        </button>
      }
      summary={
        !isLoading && !error && sections.length > 0 ? (
          <div className="grid gap-3 sm:grid-cols-3 xl:max-w-3xl">
            <Summary label="일정 유형" value={`${sections.length}개`} />
            <Summary label="노선 표" value={`${totals.routeCount}개`} />
            <Summary label="전체 운행" value={`${totals.scheduleCount}회`} />
          </div>
        ) : undefined
      }
    >
      {isImportOpen ? (
        <div className="mb-6 space-y-6">
          <ShuttleCsvImport
            onError={handleError}
            onImported={showImportedType}
            onNotify={(tone, message) => showToast(message, tone)}
          />
          {references ? (
            <ShuttlePasteImport
              routes={references.routes}
              scheduleTypes={references.scheduleTypes}
              stations={references.stations}
              getScheduleTypeLabel={getScheduleTypeLabel}
              onError={handleError}
              onNotify={(tone, message) => showToast(message, tone)}
              onImported={async (_routeId, scheduleType) => showImportedType(scheduleType)}
            />
          ) : (
            <AdminPanel title="시간표 붙여넣기 등록">
              <p className="text-sm text-slate-500">노선과 정류장 정보를 불러오는 중입니다.</p>
            </AdminPanel>
          )}
        </div>
      ) : null}

      {isLoading ? (
        <AdminPanel title="전체 시간표 로딩">
          <div className="text-sm text-slate-500">노선과 정류장별 시간을 불러오는 중입니다.</div>
        </AdminPanel>
      ) : error ? (
        <AdminPanel title="시간표를 불러오지 못했습니다">
          <div className="flex flex-col items-start gap-4">
            <p className="text-sm text-rose-600">{error}</p>
            <button
              type="button"
              onClick={() => void loadTimetable()}
              className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white transition hover:bg-blue-700"
            >
              다시 시도
            </button>
          </div>
        </AdminPanel>
      ) : sections.length === 0 ? (
        <AdminPanel title="등록된 시간표가 없습니다">
          <p className="text-sm text-slate-500">
            [시간표 가져오기]로 CSV나 붙여넣기로 시간표를 등록하면 이곳에 표시됩니다.
          </p>
        </AdminPanel>
      ) : (
        <>
          <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
            <h2 className="text-base font-semibold text-slate-900">일정 유형 바로가기</h2>
            <nav className="mt-4 flex flex-wrap gap-2" aria-label="일정 유형 바로가기">
              {sections.map((section) => (
                <a
                  key={section.schedule_type}
                  href={`#${section.anchor_id}`}
                  className="inline-flex items-center gap-2 rounded-full border border-blue-200 bg-blue-50 px-4 py-2 text-sm font-semibold text-blue-700 transition hover:border-blue-600 hover:bg-blue-600 hover:text-white"
                >
                  <span>{section.schedule_type_name}</span>
                  <span className="rounded-full bg-white/80 px-2 py-0.5 text-xs text-blue-700">
                    {section.schedule_count}
                  </span>
                </a>
              ))}
            </nav>
          </section>

          <div className="mt-6 space-y-8">
            {sections.map((section) => (
              <section key={section.schedule_type} id={section.anchor_id} className="scroll-mt-6">
                <div className="mb-4 flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-xl font-semibold text-slate-900">
                        {section.schedule_type_name}
                      </h2>
                      <span className="font-mono text-xs text-slate-400">{section.schedule_type}</span>
                      {!section.is_active ? (
                        <span className="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs font-semibold text-amber-700">
                          비활성
                        </span>
                      ) : null}
                      {section.is_base_type ? (
                        <span className="rounded-full border border-slate-200 bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-600">
                          기본 유형
                        </span>
                      ) : null}
                    </div>
                    <p className="mt-1 text-sm text-slate-500">
                      {section.route_count}개 노선 · {section.schedule_count}회 운행
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={() => downloadTimetableCsv(section)}
                      className={TOOL_BUTTON}
                    >
                      CSV 내보내기
                    </button>
                    <button
                      type="button"
                      onClick={() => setClearTarget({ section })}
                      className={DANGER_BUTTON}
                    >
                      시간표 비우기
                    </button>
                    <button
                      type="button"
                      onClick={() => setDeleteTypeCode(section.schedule_type)}
                      disabled={section.is_base_type}
                      title={
                        section.is_base_type
                          ? "요일·공휴일 기본 유형은 삭제할 수 없습니다."
                          : "회차·예외·유형을 함께 삭제합니다."
                      }
                      className={DANGER_BUTTON}
                    >
                      유형 삭제
                    </button>
                  </div>
                </div>

                <div className="space-y-5">
                  {section.routes.map((route) => (
                    <article
                      key={`${section.schedule_type}-${route.route_id}`}
                      className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm"
                    >
                      <div className="flex flex-col gap-2 border-b border-slate-200 bg-slate-50 px-5 py-3 sm:flex-row sm:items-center sm:justify-between">
                        <div className="flex flex-wrap items-baseline gap-x-3">
                          <h3 className="font-semibold text-slate-900">{route.route_name}</h3>
                          <span className="text-sm text-slate-500">{route.schedule_count}회 운행</span>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <button
                            type="button"
                            onClick={() => startEditing(section.schedule_type, route.route_id)}
                            disabled={editingKey !== null}
                            title={editingKey !== null ? "편집 중인 표를 먼저 저장하거나 취소하세요." : undefined}
                            className="rounded-lg border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-semibold text-blue-700 transition hover:bg-blue-100 disabled:cursor-not-allowed disabled:opacity-50"
                          >
                            표 편집
                          </button>
                          <button
                            type="button"
                            onClick={() => downloadTimetableCsv(section, route.route_id)}
                            className={TOOL_BUTTON}
                          >
                            CSV
                          </button>
                          <button
                            type="button"
                            onClick={() => setClearTarget({ section, routeId: route.route_id })}
                            disabled={editingKey === `${section.schedule_type}:${route.route_id}`}
                            className={DANGER_BUTTON}
                          >
                            노선 시간표 삭제
                          </button>
                        </div>
                      </div>

                      {editingKey === `${section.schedule_type}:${route.route_id}` ? (
                        <TimetableRouteEditor
                          section={section}
                          route={route}
                          stations={references?.stations ?? null}
                          onCancel={() => setEditingKey(null)}
                          onSaved={async () => {
                            setEditingKey(null);
                            await loadTimetable();
                          }}
                          onStale={async () => {
                            setEditingKey(null);
                            await loadTimetable();
                          }}
                          onError={handleError}
                        />
                      ) : (
                        <div
                          className="max-w-full overflow-x-auto"
                          role="region"
                          aria-label={`${section.schedule_type_name} ${route.route_name} 시간표`}
                          tabIndex={0}
                        >
                          <table className="min-w-max border-separate border-spacing-0 text-sm">
                            <thead>
                              <tr>
                                <th
                                  scope="col"
                                  className="sticky left-0 top-0 z-30 min-w-16 border-b border-r border-slate-200 bg-blue-100 px-4 py-3 text-center font-semibold text-slate-800"
                                >
                                  회차
                                </th>
                                {route.stations.map((station) => (
                                  <th
                                    key={station.station_id}
                                    scope="col"
                                    className="sticky top-0 z-20 min-w-32 max-w-48 border-b border-r border-slate-200 bg-blue-50 px-4 py-3 text-center font-semibold text-slate-800 last:border-r-0"
                                  >
                                    <span className="whitespace-normal break-keep">
                                      {station.station_name}
                                    </span>
                                  </th>
                                ))}
                              </tr>
                            </thead>
                            <tbody>
                              {route.rows.map((row) => (
                                <tr key={row.schedule_id} className="group">
                                  <th
                                    scope="row"
                                    className="sticky left-0 z-10 border-b border-r border-slate-200 bg-slate-50 px-4 py-3 text-center font-semibold text-blue-700 group-last:border-b-0 group-hover:bg-blue-50"
                                  >
                                    {row.number}
                                  </th>
                                  {row.times.map((time, index) => (
                                    <td
                                      key={`${row.schedule_id}-${route.stations[index]?.station_id ?? index}`}
                                      className={`border-b border-r border-slate-200 px-4 py-3 text-center last:border-r-0 group-last:border-b-0 group-hover:bg-blue-50/40 ${
                                        time === "—" ? "text-slate-300" : "text-slate-700"
                                      }`}
                                    >
                                      {time}
                                    </td>
                                  ))}
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </article>
                  ))}
                </div>
              </section>
            ))}
          </div>
        </>
      )}

      {clearTarget ? (
        <DangerConfirmModal
          title={
            clearRoute
              ? `'${clearTarget.section.schedule_type_name}' ${clearRoute.route_name} 시간표 삭제`
              : `'${clearTarget.section.schedule_type_name}' 시간표 비우기`
          }
          confirmLabel={`회차 ${clearCount}개 삭제`}
          typedConfirmation={clearRoute ? undefined : clearTarget.section.schedule_type_name}
          busy={isClearing}
          onClose={() => setClearTarget(null)}
          onConfirm={() => void confirmClear()}
          extraActions={
            <button
              type="button"
              onClick={() => downloadTimetableCsv(clearTarget.section, clearTarget.routeId)}
              disabled={isClearing}
              className="rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60"
            >
              CSV로 백업
            </button>
          }
        >
          <p>
            {clearRoute
              ? `${clearRoute.route_name} 노선의 회차 ${clearCount}개를 삭제합니다.`
              : `${clearTarget.section.route_count}개 노선의 회차 ${clearCount}개를 모두 삭제합니다.`}{" "}
            일정 유형과 일정 예외는 그대로 남습니다.
          </p>
          <p className="text-slate-500">
            되돌릴 수 없습니다. 지우기 전에 [CSV로 백업]을 받아 두면 가져오기로 다시 등록할 수 있습니다.
            지연 제보에서 확정한 이 회차들의 결행·정상 기록도 함께 사라집니다.
          </p>
          {clearTarget.section.is_active && !clearRoute ? (
            <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-amber-800">
              이 유형이 적용되는 날에는 앱에 셔틀 시간표가 나오지 않게 됩니다.
            </p>
          ) : null}
        </DangerConfirmModal>
      ) : null}

      {deleteTypeCode ? (
        <ScheduleTypeDeleteModal
          scheduleType={deleteTypeCode}
          onClose={() => setDeleteTypeCode(null)}
          onChanged={async () => {
            await loadTimetable();
            if (references) void loadReferences();
          }}
          onError={handleError}
        />
      ) : null}
    </AdminShell>
  );
}

function Summary({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-xl border border-slate-200 bg-slate-50 px-4 py-3">
      <div className="text-xs font-medium text-slate-500">{label}</div>
      <div className="mt-1 text-lg font-semibold text-slate-900">{value}</div>
    </div>
  );
}
