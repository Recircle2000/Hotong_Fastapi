import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { AdminPanel } from "../components/AdminPanel";
import { ApiError } from "../lib/api";
import { getScheduleCalendar, type ScheduleCalendarDay } from "../lib/shuttleTimetableApi";
import { useToast } from "../toast/ToastProvider";

const WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];
const DAYS = 28;

function kstToday() {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul" }).format(new Date());
}

function parts(value: string) {
  const [year, month, day] = value.split("-").map(Number);
  const weekday = new Date(Date.UTC(year, month - 1, day)).getUTCDay();
  return { month, day, weekday };
}

function shiftDate(value: string, days: number) {
  const [year, month, day] = value.split("-").map(Number);
  const next = new Date(Date.UTC(year, month - 1, day + days));
  return next.toISOString().slice(0, 10);
}

/**
 * 앞으로 4주 동안 날짜마다 앱에 나가는 일정 유형. 앱과 같은 판단 로직을 서버에서 돌린다.
 * 예외·공휴일을 고친 뒤 의도대로 바뀌었는지, 시간표가 비는 날이 없는지 확인하는 용도다.
 */
export function ScheduleCalendarPanel({ refreshKey }: { refreshKey: unknown }) {
  const { showToast } = useToast();
  const [start, setStart] = useState(kstToday);
  const [days, setDays] = useState<ScheduleCalendarDay[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  // 화살표를 빠르게 누르거나 목록이 연달아 바뀌면 요청이 겹친다. 마지막 요청의 응답만 화면에 쓴다.
  const requestSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++requestSeq.current;
    setIsLoading(true);
    try {
      const result = await getScheduleCalendar(start, DAYS);
      if (seq === requestSeq.current) setDays(result);
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      showToast(
        reason instanceof ApiError ? reason.message : "운행 달력을 불러오지 못했습니다.",
        "error",
      );
    } finally {
      if (seq === requestSeq.current) setIsLoading(false);
    }
  }, [showToast, start]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  const problemCount = days.filter((day) => day.problem).length;
  // 첫 주를 일요일부터 맞추려고 앞을 빈 칸으로 채운다.
  const leading = days.length > 0 ? parts(days[0].date).weekday : 0;

  return (
    <AdminPanel
      title="날짜별 적용 유형"
      description="예외와 공휴일을 반영해 날짜마다 앱에 어떤 시간표가 나가는지 보여 줍니다."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setStart((current) => shiftDate(current, -DAYS))}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 transition hover:bg-slate-50"
            aria-label="이전 4주"
          >
            ←
          </button>
          <input
            type="date"
            value={start}
            onChange={(event) => event.target.value && setStart(event.target.value)}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
            aria-label="시작 날짜"
          />
          <button
            type="button"
            onClick={() => setStart((current) => shiftDate(current, DAYS))}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 transition hover:bg-slate-50"
            aria-label="다음 4주"
          >
            →
          </button>
          <button
            type="button"
            onClick={() => setStart(kstToday())}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 transition hover:bg-slate-50"
          >
            오늘
          </button>
        </div>
      }
    >
      {problemCount > 0 ? (
        <p className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm font-medium text-rose-700">
          이 기간에 앱 시간표가 비는 날이 {problemCount}일 있습니다. 빨간 칸에 마우스를 올리면 이유가 보입니다.
        </p>
      ) : null}

      <div className={`grid grid-cols-7 gap-1.5 text-xs ${isLoading ? "opacity-60" : ""}`}>
        {WEEKDAYS.map((weekday, index) => (
          <div
            key={weekday}
            className={`pb-1 text-center font-semibold ${
              index === 0 ? "text-rose-600" : index === 6 ? "text-blue-600" : "text-slate-500"
            }`}
          >
            {weekday}
          </div>
        ))}
        {Array.from({ length: leading }, (_, index) => (
          <div key={`blank-${index}`} />
        ))}
        {days.map((day) => {
          const { month, day: dayOfMonth, weekday } = parts(day.date);
          const tone = day.problem
            ? "border-rose-300 bg-rose-50 text-rose-800"
            : day.is_base_type
              ? "border-slate-200 bg-white text-slate-700"
              : "border-blue-200 bg-blue-50 text-blue-800";
          return (
            <div
              key={day.date}
              title={day.problem ?? undefined}
              className={`min-h-16 rounded-lg border px-2 py-1.5 ${tone}`}
            >
              <div
                className={`font-semibold ${
                  day.is_holiday || weekday === 0
                    ? "text-rose-600"
                    : weekday === 6
                      ? "text-blue-600"
                      : "text-slate-500"
                }`}
              >
                {dayOfMonth === 1 || day.date === days[0].date ? `${month}/${dayOfMonth}` : dayOfMonth}
                {day.is_holiday ? <span className="ml-1 font-normal">공휴일</span> : null}
              </div>
              {day.schedule_type ? (
                <Link
                  to={`/shuttle?type=${encodeURIComponent(day.schedule_type)}`}
                  className="mt-1 block truncate font-medium hover:underline"
                >
                  {day.schedule_type_name}
                </Link>
              ) : (
                <div className="mt-1 font-medium">시간표 없음</div>
              )}
            </div>
          );
        })}
      </div>

      <div className="mt-3 flex flex-wrap gap-4 text-xs text-slate-500">
        <span className="inline-flex items-center gap-1.5">
          <span className="h-3 w-3 rounded border border-slate-200 bg-white" /> 요일 기본 유형
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-3 w-3 rounded border border-blue-200 bg-blue-50" /> 예외로 바뀐 날
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-3 w-3 rounded border border-rose-300 bg-rose-50" /> 앱 시간표가 비는 날
        </span>
      </div>
    </AdminPanel>
  );
}
