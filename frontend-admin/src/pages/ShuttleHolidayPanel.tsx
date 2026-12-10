import { FormEvent, useCallback, useEffect, useState } from "react";

import { AdminPanel } from "../components/AdminPanel";
import { ApiError } from "../lib/api";
import {
  type AdminHoliday,
  createAdminHoliday,
  deleteAdminHoliday,
  getAdminHolidays,
  setAdminHolidayActive,
  syncAdminHolidays,
} from "../lib/holidayApi";
import { useToast } from "../toast/ToastProvider";

const WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];

function errorMessage(reason: unknown, fallback: string) {
  return reason instanceof ApiError ? reason.message : fallback;
}

function currentKstYear() {
  return Number(new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul", year: "numeric" }).format(new Date()));
}

function formatDate(value: string) {
  const [year, month, day] = value.split("-").map(Number);
  const weekday = WEEKDAYS[new Date(Date.UTC(year, month - 1, day)).getUTCDay()];
  return `${month}/${day} (${weekday})`;
}

/**
 * 셔틀 일정 판단에 쓰는 공휴일. 서버가 매일 한국천문연구원 특일정보를 받아 오고,
 * 여기서는 학교 재량 휴일을 더하거나 특정 공휴일을 끌 수 있다.
 * '적용 일정' 열로 예외 일정과 겹친 결과(예: 방학 중 공휴일 → 미운행)를 바로 확인한다.
 * refreshKey가 바뀌면(예외 일정 저장 등) 적용 일정을 다시 읽는다.
 * 공휴일을 바꾸면 onChanged로 알려 날짜별 적용 유형 같은 다른 패널도 다시 읽게 한다.
 */
export function ShuttleHolidayPanel({
  refreshKey,
  onChanged,
}: {
  refreshKey: unknown;
  onChanged?: () => void;
}) {
  const { showToast } = useToast();
  const [year, setYear] = useState(currentKstYear);
  const [holidays, setHolidays] = useState<AdminHoliday[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isSyncing, setIsSyncing] = useState(false);
  const [newDate, setNewDate] = useState("");
  const [newName, setNewName] = useState("");

  const load = useCallback(async () => {
    setIsLoading(true);
    try {
      setHolidays(await getAdminHolidays(year));
    } catch (reason) {
      showToast(errorMessage(reason, "공휴일을 불러오지 못했습니다."), "error");
    } finally {
      setIsLoading(false);
    }
  }, [showToast, year]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  async function sync() {
    setIsSyncing(true);
    try {
      const result = await syncAdminHolidays(year);
      showToast(`${year}년 동기화: 추가 ${result.added} · 변경 ${result.updated} · 삭제 ${result.removed}`, "success");
      onChanged?.();
      await load();
    } catch (reason) {
      showToast(errorMessage(reason, "공휴일을 받아 오지 못했습니다."), "error");
    } finally {
      setIsSyncing(false);
    }
  }

  async function add(event: FormEvent) {
    event.preventDefault();
    if (!newDate || !newName.trim()) {
      showToast("날짜와 이름을 입력하세요.", "error");
      return;
    }
    try {
      await createAdminHoliday(newDate, newName.trim());
      showToast("공휴일을 추가했습니다.", "success");
      onChanged?.();
      setNewDate("");
      setNewName("");
      if (Number(newDate.slice(0, 4)) === year) await load();
      else setYear(Number(newDate.slice(0, 4)));
    } catch (reason) {
      showToast(errorMessage(reason, "공휴일을 추가하지 못했습니다."), "error");
    }
  }

  async function toggle(holiday: AdminHoliday) {
    try {
      await setAdminHolidayActive(holiday.id, !holiday.is_active);
      onChanged?.();
      await load();
    } catch (reason) {
      showToast(errorMessage(reason, "공휴일을 바꾸지 못했습니다."), "error");
    }
  }

  async function remove(holiday: AdminHoliday) {
    if (!window.confirm(`${formatDate(holiday.date)} ${holiday.name}을(를) 삭제할까요?`)) return;
    try {
      await deleteAdminHoliday(holiday.id);
      onChanged?.();
      await load();
    } catch (reason) {
      showToast(errorMessage(reason, "공휴일을 삭제하지 못했습니다."), "error");
    }
  }

  return (
    <AdminPanel
      title="공휴일"
      description="매일 한국천문연구원 특일정보를 받아 옵니다. 끈 공휴일은 평일로 처리합니다."
      actions={
        <div className="flex items-center gap-2">
          <button type="button" onClick={() => setYear(year - 1)} className="rounded-md border border-slate-200 px-2 py-1 text-sm text-slate-700">
            ‹
          </button>
          <span className="text-sm font-semibold tabular-nums text-slate-900">{year}년</span>
          <button type="button" onClick={() => setYear(year + 1)} className="rounded-md border border-slate-200 px-2 py-1 text-sm text-slate-700">
            ›
          </button>
          <button
            type="button"
            onClick={() => void sync()}
            disabled={isSyncing}
            className="rounded-md border border-slate-300 bg-white px-3 py-1 text-sm text-slate-700 hover:bg-slate-50 disabled:text-slate-400"
          >
            {isSyncing ? "받는 중..." : "지금 받아 오기"}
          </button>
        </div>
      }
    >
      <form onSubmit={(event) => void add(event)} className="mb-4 flex flex-wrap gap-2">
        <input
          type="date"
          value={newDate}
          onChange={(event) => setNewDate(event.target.value)}
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm"
        />
        <input
          value={newName}
          onChange={(event) => setNewName(event.target.value)}
          placeholder="이름 (예: 개교기념일)"
          maxLength={100}
          className="min-w-48 flex-1 rounded-lg border border-slate-300 px-3 py-2 text-sm"
        />
        <button type="submit" className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-700">
          직접 추가
        </button>
      </form>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead className="text-xs text-slate-500">
            <tr>
              <th className="py-2 pr-3">날짜</th>
              <th className="py-2 pr-3">이름</th>
              <th className="py-2 pr-3">적용 일정</th>
              <th className="py-2">관리</th>
            </tr>
          </thead>
          <tbody>
            {holidays.map((holiday) => (
              <tr key={holiday.id} className={`border-t border-slate-100 ${holiday.is_active ? "" : "text-slate-400"}`}>
                <td className="py-2 pr-3 tabular-nums">{formatDate(holiday.date)}</td>
                <td className="py-2 pr-3">
                  {holiday.name}
                  {holiday.source === "manual" ? <span className="ml-2 text-xs text-blue-600">직접 추가</span> : null}
                  {holiday.is_active ? null : <span className="ml-2 text-xs">꺼짐</span>}
                </td>
                <td className="py-2 pr-3">{holiday.schedule_type_name ?? <span className="text-slate-400">-</span>}</td>
                <td className="py-2">
                  <div className="flex gap-1.5">
                    <button type="button" onClick={() => void toggle(holiday)} className="rounded-md border border-slate-200 px-2 py-1 text-xs text-slate-700">
                      {holiday.is_active ? "끄기" : "켜기"}
                    </button>
                    {holiday.source === "manual" ? (
                      <button type="button" onClick={() => void remove(holiday)} className="rounded-md border border-rose-200 px-2 py-1 text-xs text-rose-700">
                        삭제
                      </button>
                    ) : null}
                  </div>
                </td>
              </tr>
            ))}
            {!isLoading && holidays.length === 0 ? (
              <tr>
                <td colSpan={4} className="py-6 text-center text-slate-400">
                  {year}년 공휴일이 아직 없습니다. 발표 전이면 비어 있을 수 있습니다.
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </AdminPanel>
  );
}
