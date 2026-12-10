import { FormEvent, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthProvider";
import { AdminShell } from "../components/AdminShell";
import { AdminPanel } from "../components/AdminPanel";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { ApiError } from "../lib/api";
import {
  clearShuttleCache,
  createShuttleScheduleException,
  createShuttleScheduleType,
  deleteShuttleScheduleException,
  getShuttleScheduleExceptions,
  getShuttleScheduleTypes,
  updateShuttleScheduleException,
  updateShuttleScheduleType,
} from "../lib/shuttleApi";
import type {
  ShuttleScheduleException,
  ShuttleScheduleExceptionPayload,
  ShuttleScheduleType,
} from "../lib/shuttleTypes";
import { useToast } from "../toast/ToastProvider";
import { ShuttleHolidayPanel } from "./ShuttleHolidayPanel";
import { getScheduleTypeSummaries, type ScheduleTypeSummary } from "../lib/shuttleTimetableApi";
import { ScheduleCalendarPanel } from "./ScheduleCalendarPanel";
import { ScheduleTypeCopyModal } from "./ScheduleTypeCopyModal";
import { ScheduleTypeDeleteModal } from "./ScheduleTypeDeleteModal";
import {
  ExceptionForm,
  ExceptionTable,
  type ExceptionFormState,
  ScheduleTypeForm,
  ScheduleTypeTable,
  SummaryCard,
  type ScheduleTypeFormState,
} from "./shuttlePageParts";

type BannerState = {
  tone: "success" | "error";
  message: string;
} | null;

const EMPTY_TYPE_FORM: ScheduleTypeFormState = {
  code: "",
  name: "",
  is_activate: true,
};

const EMPTY_EXCEPTION_FORM: ExceptionFormState = {
  id: null,
  start_date: "",
  end_date: "",
  schedule_type: "",
  reason: "",
  is_activate: true,
  include_weekday: true,
  include_weekday_friday: true,
  include_saturday: false,
  include_sunday: false,
  include_holiday: false,
};

export function ShuttleScheduleTypesPage() {
  const navigate = useNavigate();
  const { logout } = useAuth();
  const { showToast } = useToast();
  useDocumentTitle("셔틀 일정 유형");

  const [banner, setBanner] = useState<BannerState>(null);
  const [scheduleTypes, setScheduleTypes] = useState<ShuttleScheduleType[]>([]);
  const [exceptions, setExceptions] = useState<ShuttleScheduleException[]>([]);
  const [typeForm, setTypeForm] = useState<ScheduleTypeFormState>(EMPTY_TYPE_FORM);
  const [editingTypeCode, setEditingTypeCode] = useState<string | null>(null);
  const [exceptionForm, setExceptionForm] = useState<ExceptionFormState>(EMPTY_EXCEPTION_FORM);
  const [isBootstrapping, setIsBootstrapping] = useState(true);
  const [isSavingType, setIsSavingType] = useState(false);
  const [isSavingException, setIsSavingException] = useState(false);
  const [deleteTypeCode, setDeleteTypeCode] = useState<string | null>(null);
  const [summaries, setSummaries] = useState<ScheduleTypeSummary[]>([]);
  const [copySource, setCopySource] = useState<ScheduleTypeSummary | null>(null);
  // 공휴일처럼 이 화면 state 밖에서 바뀐 것을 날짜별 적용 유형에 알리는 신호
  const [calendarVersion, setCalendarVersion] = useState(0);
  const [isClearingCache, setIsClearingCache] = useState(false);

  async function handleUnauthorized() {
    await logout();
    navigate("/login", { replace: true, state: { from: "/shuttle/schedule-types" } });
  }


  function showSuccessToast(message: string) {
    showToast(message, "success");
  }

  function showErrorToast(message: string) {
    showToast(message, "error");
  }

  async function handleError(error: unknown, fallbackMessage: string) {
    if (error instanceof ApiError && error.status === 401) {
      await handleUnauthorized();
      return;
    }
    const message =
      error instanceof ApiError
        ? error.message
        : error instanceof Error
          ? error.message
          : fallbackMessage;
    showErrorToast(message);
  }

  useEffect(() => {
    if (!banner) {
      return;
    }

    showToast(banner.message, banner.tone === "success" ? "success" : "error");
    setBanner(null);
  }, [banner, showToast]);

  const summaryMap = useMemo(
    () => new Map(summaries.map((summary) => [summary.schedule_type, summary])),
    [summaries],
  );

  // 부모가 다시 그려질 때마다 달력을 새로 읽지 않도록 바뀐 값이 있을 때만 새 키를 만든다.
  const calendarRefreshKey = useMemo(
    () => [scheduleTypes, exceptions, summaries, calendarVersion],
    [scheduleTypes, exceptions, summaries, calendarVersion],
  );

  async function refreshSummaries() {
    try {
      setSummaries(await getScheduleTypeSummaries());
    } catch (error) {
      await handleError(error, "유형별 시간표 수를 불러오지 못했습니다.");
    }
  }

  async function refreshTypesAndExceptions() {
    const [nextTypes, nextExceptions] = await Promise.all([
      getShuttleScheduleTypes(),
      getShuttleScheduleExceptions(),
    ]);
    setScheduleTypes(nextTypes);
    setExceptions(nextExceptions);
    await refreshSummaries();
  }

  async function loadReferences() {
    setIsBootstrapping(true);
    try {
      const [nextScheduleTypes, nextExceptions] = await Promise.all([
        getShuttleScheduleTypes(),
        getShuttleScheduleExceptions(),
      ]);
      setScheduleTypes(nextScheduleTypes);
      setExceptions(nextExceptions);
    } catch (error) {
      await handleError(error, "셔틀 데이터를 불러오지 못했습니다.");
    } finally {
      setIsBootstrapping(false);
    }
  }

  useEffect(() => {
    void loadReferences();
    void refreshSummaries();
  }, []);

  function getScheduleTypeLabel(code: string) {
    const match = scheduleTypes.find((item) => item.schedule_type === code);
    if (!match) return code;
    return `${match.schedule_type_name}${match.is_activate ? "" : " (비활성화)"}`;
  }

  function resetTypeForm() {
    setEditingTypeCode(null);
    setTypeForm(EMPTY_TYPE_FORM);
  }

  function resetExceptionForm() {
    setExceptionForm(EMPTY_EXCEPTION_FORM);
  }

  async function handleTypeSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();

    if (!typeForm.code.trim() || !typeForm.name.trim()) {
      setBanner({ tone: "error", message: "일정 유형 코드와 이름을 입력하세요." });
      return;
    }

    setIsSavingType(true);

    try {
      if (editingTypeCode) {
        await updateShuttleScheduleType(editingTypeCode, {
          schedule_type_name: typeForm.name.trim(),
          is_activate: typeForm.is_activate,
        });
        setBanner({ tone: "success", message: "일정 유형을 수정했습니다." });
      } else {
        await createShuttleScheduleType({
          schedule_type: typeForm.code.trim(),
          schedule_type_name: typeForm.name.trim(),
          is_activate: typeForm.is_activate,
        });
        setBanner({ tone: "success", message: "일정 유형을 추가했습니다." });
      }

      resetTypeForm();
      setScheduleTypes(await getShuttleScheduleTypes());
      await refreshSummaries();
    } catch (error) {
      await handleError(error, "일정 유형 저장에 실패했습니다.");
    } finally {
      setIsSavingType(false);
    }
  }

  async function handleExceptionSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();

    if (
      !exceptionForm.start_date ||
      !exceptionForm.end_date ||
      !exceptionForm.schedule_type
    ) {
      setBanner({ tone: "error", message: "예외 기간과 일정 유형을 입력하세요." });
      return;
    }

    const payload: ShuttleScheduleExceptionPayload = {
      start_date: exceptionForm.start_date,
      end_date: exceptionForm.end_date,
      schedule_type: exceptionForm.schedule_type,
      reason: exceptionForm.reason.trim(),
      is_activate: exceptionForm.is_activate,
      include_weekday: exceptionForm.include_weekday,
      include_weekday_friday: exceptionForm.include_weekday_friday,
      include_saturday: exceptionForm.include_saturday,
      include_sunday: exceptionForm.include_sunday,
      include_holiday: exceptionForm.include_holiday,
    };

    setIsSavingException(true);

    try {
      if (exceptionForm.id) {
        await updateShuttleScheduleException(exceptionForm.id, payload);
        setBanner({ tone: "success", message: "일정 예외를 수정했습니다." });
      } else {
        await createShuttleScheduleException(payload);
        setBanner({ tone: "success", message: "일정 예외를 추가했습니다." });
      }

      resetExceptionForm();
      setExceptions(await getShuttleScheduleExceptions());
      await refreshSummaries();
    } catch (error) {
      await handleError(error, "일정 예외 저장에 실패했습니다.");
    } finally {
      setIsSavingException(false);
    }
  }

  async function removeException(exceptionId: number) {
    if (!window.confirm("이 일정 예외를 삭제하시겠습니까?")) {
      return;
    }

    try {
      await deleteShuttleScheduleException(exceptionId);
      setBanner({ tone: "success", message: "일정 예외를 삭제했습니다." });
      setExceptions(await getShuttleScheduleExceptions());
      resetExceptionForm();
      await refreshSummaries();
    } catch (error) {
      await handleError(error, "일정 예외 삭제에 실패했습니다.");
    }
  }

  async function handleClearCache() {
    if (!window.confirm("셔틀 캐시를 모두 비우시겠습니까?")) {
      return;
    }

    setIsClearingCache(true);

    try {
      const response = await clearShuttleCache();
      setBanner({ tone: "success", message: response.message || "셔틀 캐시를 비웠습니다." });
    } catch (error) {
      await handleError(error, "캐시 비우기에 실패했습니다.");
    } finally {
      setIsClearingCache(false);
    }
  }

  return (
    <AdminShell
      title="셔틀 일정 유형"
      description="일정 유형과 일정 예외, 공휴일로 날짜마다 어떤 시간표가 나갈지 정합니다."
      actions={
        <button
          type="button"
          onClick={handleClearCache}
          className="rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60"
          disabled={isClearingCache}
        >
          {isClearingCache ? "비우는 중..." : "셔틀 캐시 비우기"}
        </button>
      }
      summary={
        <>
          <div className="motion-enter motion-enter-delay-1 grid gap-3 sm:grid-cols-3 xl:max-w-3xl">
            <SummaryCard label="일정 유형" value={String(scheduleTypes.length)} />
            <SummaryCard
              label="활성 유형"
              value={String(scheduleTypes.filter((item) => item.is_activate).length)}
            />
            <SummaryCard label="예외 일정" value={String(exceptions.length)} />
          </div>
        </>
      }
    >
      {isBootstrapping ? (
        <AdminPanel title="셔틀 데이터 로딩">
          <div className="text-sm text-slate-500">관리 데이터를 불러오는 중입니다.</div>
        </AdminPanel>
      ) : (
        <>
          <div className="grid gap-6 xl:grid-cols-2">
            <AdminPanel title="일정 유형">
              <ScheduleTypeForm
                form={typeForm}
                editingTypeCode={editingTypeCode}
                onChange={setTypeForm}
                onReset={resetTypeForm}
                onSubmit={handleTypeSubmit}
                isSaving={isSavingType}
              />
              <ScheduleTypeTable
                scheduleTypes={scheduleTypes}
                summaries={summaryMap}
                onCopy={setCopySource}
                onEdit={(scheduleType) => {
                  setEditingTypeCode(scheduleType.schedule_type);
                  setTypeForm({
                    code: scheduleType.schedule_type,
                    name: scheduleType.schedule_type_name,
                    is_activate: scheduleType.is_activate,
                  });
                }}
                onDelete={(scheduleType) => setDeleteTypeCode(scheduleType)}
              />
            </AdminPanel>

            <AdminPanel title="일정 예외">
              <ExceptionForm
                form={exceptionForm}
                scheduleTypes={scheduleTypes}
                getScheduleTypeLabel={getScheduleTypeLabel}
                onChange={setExceptionForm}
                onReset={resetExceptionForm}
                onSubmit={handleExceptionSubmit}
                isSaving={isSavingException}
              />
              <ExceptionTable
                exceptions={exceptions}
                onEdit={(exception) =>
                  setExceptionForm({
                    id: exception.id,
                    start_date: exception.start_date,
                    end_date: exception.end_date,
                    schedule_type: exception.schedule_type,
                    reason: exception.reason ?? "",
                    is_activate: exception.is_activate,
                    include_weekday: exception.include_weekday,
                    include_weekday_friday: exception.include_weekday_friday,
                    include_saturday: exception.include_saturday,
                    include_sunday: exception.include_sunday,
                    include_holiday: exception.include_holiday,
                  })
                }
                onDelete={(exceptionId) => void removeException(exceptionId)}
              />
            </AdminPanel>
          </div>

          <div className="mt-6">
            <ScheduleCalendarPanel refreshKey={calendarRefreshKey} />
          </div>

          <div className="mt-6">
            <ShuttleHolidayPanel
              refreshKey={exceptions}
              onChanged={() => setCalendarVersion((version) => version + 1)}
            />
          </div>
        </>
      )}

      {copySource ? (
        <ScheduleTypeCopyModal
          source={copySource}
          summaries={summaries}
          onClose={() => setCopySource(null)}
          onCopied={refreshTypesAndExceptions}
          onError={handleError}
        />
      ) : null}

      {deleteTypeCode ? (
        <ScheduleTypeDeleteModal
          scheduleType={deleteTypeCode}
          onClose={() => setDeleteTypeCode(null)}
          onChanged={async () => {
            resetTypeForm();
            await refreshTypesAndExceptions();
          }}
          onError={handleError}
        />
      ) : null}
    </AdminShell>
  );
}
