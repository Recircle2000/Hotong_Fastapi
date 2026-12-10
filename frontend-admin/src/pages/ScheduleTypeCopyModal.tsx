import { type FormEvent, useState } from "react";

import { AdminModal } from "../components/AdminModal";
import { copyScheduleType, type ScheduleTypeSummary } from "../lib/shuttleTimetableApi";
import { useToast } from "../toast/ToastProvider";

const INPUT =
  "w-full rounded-lg border border-slate-300 bg-white px-4 py-3 text-sm text-slate-900 outline-none focus:border-blue-500 focus:ring-4 focus:ring-blue-100";
const CODE_PATTERN = /^[A-Za-z0-9_-]{1,20}$/;

/**
 * 유형의 시간표 전체를 다른 유형으로 복사한다. 새 학기·방학 시간표를 기존 것에서 시작해
 * 시간표 관리의 [표 편집]으로 일부만 고치는 흐름을 위한 것이다.
 */
export function ScheduleTypeCopyModal({
  source,
  summaries,
  onClose,
  onCopied,
  onError,
}: {
  source: ScheduleTypeSummary;
  summaries: ScheduleTypeSummary[];
  onClose: () => void;
  onCopied: () => Promise<void> | void;
  onError: (error: unknown, fallbackMessage: string) => Promise<void> | void;
}) {
  const { showToast } = useToast();
  // 회차의 schedule_type 칸이 20자라 그보다 긴 코드의 유형에는 회차를 넣을 수 없다.
  const emptyTargets = summaries.filter(
    (item) =>
      item.schedule_type !== source.schedule_type &&
      item.schedule_count === 0 &&
      item.schedule_type.length <= 20,
  );
  const [mode, setMode] = useState<"new" | "existing">("new");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  // 새 유형은 예외를 걸기 전까지 앱에 영향이 없지만, 기본값은 꺼 둔 채 만들어 실수로 쓰이지 않게 한다.
  const [isActive, setIsActive] = useState(false);
  const [existingTarget, setExistingTarget] = useState(emptyTargets[0]?.schedule_type ?? "");
  const [isSaving, setIsSaving] = useState(false);

  const codeError =
    mode === "new" && code !== "" && !CODE_PATTERN.test(code)
      ? "영문·숫자·_·- 로 20자 이내로 입력하세요."
      : summaries.some((item) => item.schedule_type === code) && mode === "new"
        ? "이미 있는 코드입니다. 기존 유형에 복사하려면 위에서 [비어 있는 기존 유형]을 고르세요."
        : null;
  const canSubmit =
    mode === "new" ? CODE_PATTERN.test(code) && name.trim() !== "" && !codeError : existingTarget !== "";

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit) return;
    setIsSaving(true);
    try {
      const result = await copyScheduleType(
        source.schedule_type,
        mode === "new"
          ? { target_schedule_type: code, target_schedule_type_name: name.trim(), target_is_active: isActive }
          : { target_schedule_type: existingTarget },
      );
      showToast(
        `'${source.schedule_type_name}' 시간표 ${result.copied_schedule_count}회차를 ${result.target_schedule_type}(으)로 복사했습니다.`,
        "success",
      );
      await onCopied();
      onClose();
    } catch (error) {
      await onError(error, "시간표 복사에 실패했습니다.");
    } finally {
      setIsSaving(false);
    }
  }

  return (
    <AdminModal title={`'${source.schedule_type_name}' 시간표 복제`} onClose={isSaving ? () => undefined : onClose}>
      <form className="space-y-4 text-sm text-slate-700" onSubmit={(event) => void submit(event)}>
        <p>
          노선 {source.route_count}개, 회차 {source.schedule_count}개를 그대로 복사합니다. 일정 예외는 복사하지
          않으므로, 새 유형이 적용될 기간은 일정 예외로 따로 지정하세요.
        </p>

        <div className="flex flex-wrap gap-4">
          <label className="inline-flex items-center gap-2">
            <input type="radio" checked={mode === "new"} onChange={() => setMode("new")} />
            새 유형 만들기
          </label>
          <label className={`inline-flex items-center gap-2 ${emptyTargets.length === 0 ? "opacity-50" : ""}`}>
            <input
              type="radio"
              checked={mode === "existing"}
              onChange={() => setMode("existing")}
              disabled={emptyTargets.length === 0}
            />
            비어 있는 기존 유형
          </label>
        </div>

        {mode === "new" ? (
          <div className="grid gap-3 md:grid-cols-2">
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-slate-500">코드 (영문)</span>
              <input
                value={code}
                onChange={(event) => setCode(event.target.value.trim())}
                placeholder="예: Spring2027"
                className={INPUT}
                autoFocus
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-slate-500">이름</span>
              <input
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="예: 2027 1학기"
                maxLength={50}
                className={INPUT}
              />
            </label>
            {codeError ? <p className="text-xs text-rose-600 md:col-span-2">{codeError}</p> : null}
            <label className="inline-flex items-center gap-2 md:col-span-2">
              <input type="checkbox" checked={isActive} onChange={(event) => setIsActive(event.target.checked)} />
              바로 활성화 (끄면 예외에 지정해도 적용되지 않습니다)
            </label>
          </div>
        ) : (
          <select value={existingTarget} onChange={(event) => setExistingTarget(event.target.value)} className={INPUT}>
            {emptyTargets.map((item) => (
              <option key={item.schedule_type} value={item.schedule_type}>
                {item.schedule_type_name} ({item.schedule_type})
              </option>
            ))}
          </select>
        )}

        <div className="flex justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={onClose}
            disabled={isSaving}
            className="rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60"
          >
            취소
          </button>
          <button
            type="submit"
            disabled={!canSubmit || isSaving}
            className="rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-blue-700 disabled:bg-blue-300"
          >
            {isSaving ? "복사 중..." : "복사"}
          </button>
        </div>
      </form>
    </AdminModal>
  );
}
