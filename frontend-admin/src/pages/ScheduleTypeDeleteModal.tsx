import { useEffect, useState } from "react";

import { DangerConfirmModal } from "../components/DangerConfirmModal";
import { getAdminShuttleTimetable } from "../lib/api";
import { updateShuttleScheduleType } from "../lib/shuttleApi";
import { downloadTimetableCsv } from "../lib/shuttleTimetableCsv";
import {
  deleteScheduleTypeCompletely,
  getScheduleTypeDeletePreview,
  type ScheduleTypeDeletePreview,
} from "../lib/shuttleTimetableApi";
import { useToast } from "../toast/ToastProvider";

const SECONDARY_BUTTON =
  "rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60";

/** 유형 완전 삭제(회차·예외·유형). 시간표 관리와 일정 유형 화면이 같이 쓴다. */
export function ScheduleTypeDeleteModal({
  scheduleType,
  onChanged,
  onClose,
  onError,
}: {
  scheduleType: string;
  onChanged: () => Promise<void> | void;
  onClose: () => void;
  onError: (error: unknown, fallbackMessage: string) => Promise<void> | void;
}) {
  const { showToast } = useToast();
  const [preview, setPreview] = useState<ScheduleTypeDeletePreview | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getScheduleTypeDeletePreview(scheduleType)
      .then((next) => {
        if (!cancelled) setPreview(next);
      })
      .catch(async (error) => {
        if (cancelled) return;
        await onError(error, "삭제 범위를 불러오지 못했습니다.");
        onClose();
      });
    return () => {
      cancelled = true;
    };
  }, [scheduleType]);

  async function backup() {
    setBusy(true);
    try {
      const sections = await getAdminShuttleTimetable();
      const section = sections.find((item) => item.schedule_type === scheduleType);
      if (!section) {
        showToast("내보낼 시간표가 없습니다.", "error");
        return;
      }
      downloadTimetableCsv(section);
    } catch (error) {
      await onError(error, "시간표를 내보내지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }

  async function deactivate() {
    if (!preview) return;
    setBusy(true);
    try {
      await updateShuttleScheduleType(scheduleType, {
        schedule_type_name: preview.schedule_type_name,
        is_activate: false,
      });
      showToast(`'${preview.schedule_type_name}' 유형을 비활성화했습니다.`, "success");
      await onChanged();
      onClose();
    } catch (error) {
      await onError(error, "비활성화에 실패했습니다.");
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!preview) return;
    setBusy(true);
    try {
      const result = await deleteScheduleTypeCompletely(scheduleType);
      showToast(
        `'${preview.schedule_type_name}' 유형을 삭제했습니다. (회차 ${result.deleted_schedule_count}개, 예외 ${result.deleted_exception_count}건)`,
        "success",
      );
      await onChanged();
      onClose();
    } catch (error) {
      await onError(error, "유형 삭제에 실패했습니다.");
    } finally {
      setBusy(false);
    }
  }

  if (!preview) {
    return (
      <DangerConfirmModal title="유형 삭제" confirmLabel="삭제" confirmDisabled onClose={onClose} onConfirm={() => undefined}>
        <p className="text-slate-500">삭제 범위를 확인하는 중입니다.</p>
      </DangerConfirmModal>
    );
  }

  const name = preview.schedule_type_name;

  return (
    <DangerConfirmModal
      title={`'${name}' 유형 삭제`}
      confirmLabel="회차·예외·유형 모두 삭제"
      confirmDisabled={preview.is_base_type}
      typedConfirmation={name}
      busy={busy}
      onClose={onClose}
      onConfirm={() => void remove()}
      extraActions={
        <>
          {preview.schedule_count > 0 ? (
            <button type="button" onClick={() => void backup()} disabled={busy} className={SECONDARY_BUTTON}>
              CSV로 백업
            </button>
          ) : null}
          {/* 기본 유형은 꺼도 그 요일 앱 시간표가 비므로 비활성화도 권하지 않는다. */}
          {preview.is_active && !preview.is_base_type ? (
            <button type="button" onClick={() => void deactivate()} disabled={busy} className={SECONDARY_BUTTON}>
              비활성화만 하기
            </button>
          ) : null}
        </>
      }
    >
      {preview.is_base_type ? (
        <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-amber-800">
          요일·공휴일 기본 유형이라 삭제하거나 비활성화할 수 없습니다. 이 유형이 없거나 꺼지면 해당 요일에 앱
          시간표가 비어 버립니다. 시간표만 지우려면 시간표 관리에서 [시간표 비우기]를 사용하세요.
        </p>
      ) : (
        <p>
          아래 항목이 함께 삭제되며 되돌릴 수 없습니다. 지우기 전에 [CSV로 백업]을 받아 두면 시간표 관리의
          가져오기로 다시 등록할 수 있습니다.
        </p>
      )}

      <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-2 rounded-xl border border-slate-200 bg-slate-50 px-4 py-3">
        <dt className="text-slate-500">시간표</dt>
        <dd>
          노선 {preview.route_count}개 · 회차 {preview.schedule_count}개
        </dd>
        <dt className="text-slate-500">일정 예외</dt>
        <dd>
          {preview.exception_count}건 (적용 중 {preview.active_exception_count} · 예정{" "}
          {preview.upcoming_exception_count} · 지난 {preview.past_exception_count})
        </dd>
        {preview.run_override_count > 0 ? (
          <>
            <dt className="text-slate-500">운행 상태 기록</dt>
            <dd>지연 제보에서 확정한 결행·정상 기록 {preview.run_override_count}건</dd>
          </>
        ) : null}
      </dl>

      {!preview.is_base_type && preview.applied_today ? (
        <p className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 font-medium text-rose-700">
          오늘 앱에 이 유형 시간표가 나가고 있습니다. 삭제하면 즉시 요일 기본 시간표로 바뀝니다.
        </p>
      ) : null}
      {!preview.is_base_type &&
      (preview.active_exception_count > 0 || preview.upcoming_exception_count > 0) ? (
        <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-amber-800">
          적용 중이거나 예정된 예외가 지워지면 그 기간은 요일 기본 시간표로 운행되는 것으로 표시됩니다.
        </p>
      ) : null}
    </DangerConfirmModal>
  );
}
