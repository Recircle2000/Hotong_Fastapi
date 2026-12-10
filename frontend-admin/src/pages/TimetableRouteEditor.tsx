import { type ClipboardEvent, type KeyboardEvent, useEffect, useMemo, useRef, useState } from "react";

import { ApiError } from "../lib/api";
import { saveShuttleRouteTimetable } from "../lib/shuttleTimetableApi";
import type {
  ShuttleStation,
  ShuttleTimetableRoute,
  ShuttleTimetableSection,
} from "../lib/shuttleTypes";
import {
  hasTimeOrderError,
  isValidTime,
  normalizeTimeInput,
  parseClipboardGrid,
} from "../lib/timetableEdit";
import { useToast } from "../toast/ToastProvider";

type Column = { station_id: number; station_name: string };
type Row = { key: string; schedule_id: number | null; times: string[] };

const SMALL_BUTTON =
  "rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50";

let nextRowKey = 0;
function newRowKey() {
  nextRowKey += 1;
  return `new-${nextRowKey}`;
}

function initialRows(route: ShuttleTimetableRoute): Row[] {
  return route.rows.map((row) => ({
    key: `schedule-${row.schedule_id}`,
    schedule_id: row.schedule_id,
    times: row.times.map((time) => (time === "—" ? "" : time)),
  }));
}

/**
 * 노선 표 하나를 그 자리에서 고치는 편집기. 저장 전까지는 화면에만 반영되고,
 * 저장하면 서버가 바뀐 회차만 고치고 새 행은 만들고 빠진 행은 지운다.
 */
export function TimetableRouteEditor({
  section,
  route,
  stations,
  onCancel,
  onSaved,
  onStale,
  onError,
}: {
  section: ShuttleTimetableSection;
  route: ShuttleTimetableRoute;
  /** 열 추가용 전체 정류장. 불러오는 중이면 null */
  stations: ShuttleStation[] | null;
  onCancel: () => void;
  onSaved: () => Promise<void>;
  /** 편집하는 동안 다른 곳에서 표가 바뀌어 저장이 거부됐을 때. 편집을 닫고 표를 다시 읽는다. */
  onStale: () => Promise<void>;
  onError: (error: unknown, fallbackMessage: string) => Promise<void>;
}) {
  const { showToast } = useToast();
  const containerRef = useRef<HTMLDivElement>(null);
  const [columns, setColumns] = useState<Column[]>(() =>
    route.stations.map(({ station_id, station_name }) => ({ station_id, station_name })),
  );
  const [rows, setRows] = useState<Row[]>(() => initialRows(route));
  const [newStationId, setNewStationId] = useState("");
  const [newColumnPosition, setNewColumnPosition] = useState(String(route.stations.length));
  const [isSaving, setIsSaving] = useState(false);

  // 원래 표: 회차 → (정류장 → 시각)
  const original = useMemo(() => {
    const map = new Map<number, Map<number, string>>();
    for (const row of route.rows) {
      const times = new Map<number, string>();
      row.times.forEach((time, index) => {
        if (time !== "—") times.set(route.stations[index].station_id, time);
      });
      map.set(row.schedule_id, times);
    }
    return map;
  }, [route]);

  const summary = useMemo(() => {
    const keptIds = new Set(rows.flatMap((row) => (row.schedule_id === null ? [] : [row.schedule_id])));
    const originalColumnIds = new Set(route.stations.map((station) => station.station_id));
    const columnIds = new Set(columns.map((column) => column.station_id));
    let changedCells = 0;
    for (const row of rows) {
      if (row.schedule_id === null) continue;
      const before = original.get(row.schedule_id);
      columns.forEach((column, index) => {
        if ((before?.get(column.station_id) ?? "") !== row.times[index]) changedCells += 1;
      });
    }
    return {
      changedCells,
      addedRows: rows.filter((row) => row.schedule_id === null).length,
      deletedRows: route.rows.filter((row) => !keptIds.has(row.schedule_id)).length,
      deletedColumns: [...originalColumnIds].filter((id) => !columnIds.has(id)).length,
      addedColumns: [...columnIds].filter((id) => !originalColumnIds.has(id)).length,
      invalidCells: rows.reduce(
        (sum, row) => sum + row.times.filter((time) => time !== "" && !isValidTime(time)).length,
        0,
      ),
      emptyRows: rows.filter((row) => row.times.every((time) => time === "")).length,
      orderErrors: rows.filter((row) => hasTimeOrderError(row.times)).length,
    };
  }, [rows, columns, original, route]);

  const isDirty =
    summary.changedCells +
      summary.addedRows +
      summary.deletedRows +
      summary.deletedColumns +
      summary.addedColumns >
    0;
  const errorCount = summary.invalidCells + summary.emptyRows + summary.orderErrors;

  useEffect(() => {
    if (!isDirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [isDirty]);

  function setCell(rowIndex: number, columnIndex: number, value: string) {
    setRows((current) =>
      current.map((row, index) =>
        index === rowIndex
          ? { ...row, times: row.times.map((time, cell) => (cell === columnIndex ? value : time)) }
          : row,
      ),
    );
  }

  function focusCell(rowIndex: number, columnIndex: number) {
    containerRef.current
      ?.querySelector<HTMLInputElement>(`[data-cell="${rowIndex}-${columnIndex}"]`)
      ?.focus();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>, rowIndex: number, columnIndex: number) {
    if (event.key === "Enter") {
      event.preventDefault();
      setCell(rowIndex, columnIndex, normalizeTimeInput(event.currentTarget.value));
      focusCell(event.shiftKey ? rowIndex - 1 : rowIndex + 1, columnIndex);
    }
  }

  // 엑셀에서 여러 칸을 복사해 붙이면 그 칸부터 채운다. 행이 모자라면 새 회차로 늘린다.
  function handlePaste(event: ClipboardEvent<HTMLInputElement>, rowIndex: number, columnIndex: number) {
    const text = event.clipboardData.getData("text");
    if (!text.includes("\t") && !text.includes("\n")) return;
    event.preventDefault();
    const grid = parseClipboardGrid(text);
    setRows((current) => {
      const next = current.map((row) => ({ ...row, times: [...row.times] }));
      grid.forEach((cells, offset) => {
        const target = rowIndex + offset;
        while (next.length <= target) {
          next.push({ key: newRowKey(), schedule_id: null, times: columns.map(() => "") });
        }
        cells.forEach((value, cellOffset) => {
          const column = columnIndex + cellOffset;
          if (column < columns.length) next[target].times[column] = value;
        });
      });
      return next;
    });
  }

  function addRow() {
    setRows((current) => [
      ...current,
      { key: newRowKey(), schedule_id: null, times: columns.map(() => "") },
    ]);
    window.setTimeout(() => focusCell(rows.length, 0), 0);
  }

  function removeRow(rowIndex: number) {
    setRows((current) => current.filter((_, index) => index !== rowIndex));
  }

  function removeColumn(columnIndex: number) {
    setColumns((current) => current.filter((_, index) => index !== columnIndex));
    setRows((current) =>
      current.map((row) => ({ ...row, times: row.times.filter((_, index) => index !== columnIndex) })),
    );
    setNewColumnPosition((current) => String(Math.min(Number(current), columns.length - 1)));
  }

  function addColumn() {
    const station = stations?.find((item) => item.id === Number(newStationId));
    if (!station) return;
    const position = Math.min(Number(newColumnPosition), columns.length);
    setColumns((current) => [
      ...current.slice(0, position),
      { station_id: station.id, station_name: station.name },
      ...current.slice(position),
    ]);
    setRows((current) =>
      current.map((row) => ({
        ...row,
        times: [...row.times.slice(0, position), "", ...row.times.slice(position)],
      })),
    );
    setNewStationId("");
    setNewColumnPosition(String(columns.length + 1));
  }

  function cancel() {
    if (isDirty && !window.confirm("저장하지 않은 변경을 버릴까요?")) return;
    onCancel();
  }

  async function save() {
    if (columns.length === 0) {
      showToast("정류장 열이 하나는 있어야 합니다. 노선 시간표를 모두 지우려면 [노선 시간표 삭제]를 쓰세요.", "error");
      return;
    }
    const destructive = [
      summary.deletedRows > 0 ? `회차 ${summary.deletedRows}개 삭제` : null,
      summary.deletedColumns > 0 ? `정류장 열 ${summary.deletedColumns}개 삭제` : null,
    ].filter(Boolean);
    if (destructive.length > 0 && !window.confirm(`${destructive.join(", ")}가 포함됩니다. 저장할까요?`)) {
      return;
    }

    setIsSaving(true);
    try {
      const result = await saveShuttleRouteTimetable(section.schedule_type, route.route_id, {
        station_ids: columns.map((column) => column.station_id),
        rows: rows.map((row) => ({
          schedule_id: row.schedule_id,
          times: row.times.map((time) => (time === "" ? null : time)),
        })),
        base_schedule_ids: route.rows.map((row) => row.schedule_id),
      });
      const parts = [
        result.updated_count ? `수정 ${result.updated_count}` : null,
        result.created_count ? `추가 ${result.created_count}` : null,
        result.deleted_count ? `삭제 ${result.deleted_count}` : null,
      ].filter(Boolean);
      showToast(
        parts.length > 0 ? `${route.route_name} 시간표를 저장했습니다. (회차 ${parts.join(" · ")})` : "바뀐 내용이 없습니다.",
        "success",
      );
      await onSaved();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        showToast(`${error.message} 고친 내용은 적용되지 않았습니다.`, "error");
        await onStale();
        return;
      }
      await onError(error, "시간표 저장에 실패했습니다.");
    } finally {
      setIsSaving(false);
    }
  }

  const availableStations = (stations ?? []).filter(
    (station) => !columns.some((column) => column.station_id === station.id),
  );

  return (
    <div ref={containerRef}>
      <div className="flex flex-wrap items-center gap-2 border-b border-amber-200 bg-amber-50 px-5 py-3 text-xs text-amber-900">
        <span className="font-semibold">편집 중</span>
        <span>
          칸에 시각을 입력하세요(830, 8:30 모두 됨). 비우면 그 정류장에 서지 않습니다. 엑셀에서 여러 칸을 복사해
          붙여넣을 수 있고, Enter로 아래 칸으로 이동합니다.
        </span>
      </div>

      <div className="max-w-full overflow-x-auto">
        <table className="min-w-max border-separate border-spacing-0 text-sm">
          <thead>
            <tr>
              <th className="sticky left-0 top-0 z-30 min-w-20 border-b border-r border-slate-200 bg-blue-100 px-3 py-3 text-center font-semibold text-slate-800">
                회차
              </th>
              {columns.map((column, columnIndex) => (
                <th
                  key={column.station_id}
                  className="min-w-28 max-w-48 border-b border-r border-slate-200 bg-blue-50 px-3 py-2 text-center font-semibold text-slate-800 last:border-r-0"
                >
                  <div className="flex items-center justify-center gap-1">
                    <span className="whitespace-normal break-keep">{column.station_name}</span>
                    <button
                      type="button"
                      onClick={() => removeColumn(columnIndex)}
                      className="rounded px-1 text-slate-400 transition hover:bg-rose-100 hover:text-rose-700"
                      aria-label={`${column.station_name} 열 삭제`}
                      title="이 정류장 열 삭제"
                    >
                      ✕
                    </button>
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => {
              const orderError = hasTimeOrderError(row.times);
              const emptyRow = row.times.every((time) => time === "");
              return (
                <tr key={row.key} className={orderError || emptyRow ? "bg-amber-50" : undefined}>
                  <th
                    scope="row"
                    className="sticky left-0 z-10 border-b border-r border-slate-200 bg-slate-50 px-2 py-1.5 text-center font-semibold"
                    title={
                      orderError
                        ? "시각이 앞 정류장보다 이른 칸이 있습니다."
                        : emptyRow
                          ? "시각이 하나도 없습니다. 지우려면 ✕를 누르세요."
                          : undefined
                    }
                  >
                    <div className="flex items-center justify-center gap-1">
                      <span className={row.schedule_id === null ? "text-emerald-700" : "text-blue-700"}>
                        {row.schedule_id === null ? "새" : rowIndex + 1}
                      </span>
                      {orderError || emptyRow ? <span className="text-amber-600">!</span> : null}
                      <button
                        type="button"
                        onClick={() => removeRow(rowIndex)}
                        className="rounded px-1 text-slate-400 transition hover:bg-rose-100 hover:text-rose-700"
                        aria-label={`${rowIndex + 1}번째 회차 삭제`}
                        title="이 회차 삭제"
                      >
                        ✕
                      </button>
                    </div>
                  </th>
                  {row.times.map((time, columnIndex) => {
                    const invalid = time !== "" && !isValidTime(time);
                    const before =
                      row.schedule_id === null
                        ? null
                        : (original.get(row.schedule_id)?.get(columns[columnIndex].station_id) ?? "");
                    const changed = before !== null && before !== time;
                    return (
                      <td
                        key={columns[columnIndex].station_id}
                        className="border-b border-r border-slate-200 px-1.5 py-1 text-center last:border-r-0"
                      >
                        <input
                          data-cell={`${rowIndex}-${columnIndex}`}
                          value={time}
                          placeholder="—"
                          inputMode="numeric"
                          onChange={(event) => setCell(rowIndex, columnIndex, event.target.value)}
                          onBlur={(event) =>
                            setCell(rowIndex, columnIndex, normalizeTimeInput(event.target.value))
                          }
                          onKeyDown={(event) => handleKeyDown(event, rowIndex, columnIndex)}
                          onPaste={(event) => handlePaste(event, rowIndex, columnIndex)}
                          aria-label={`${rowIndex + 1}회차 ${columns[columnIndex].station_name}`}
                          className={`w-20 rounded-md border px-2 py-1.5 text-center text-sm outline-none transition focus:ring-2 ${
                            invalid
                              ? "border-rose-400 bg-rose-50 text-rose-700 focus:ring-rose-200"
                              : changed || row.schedule_id === null
                                ? "border-blue-300 bg-blue-50 text-slate-900 focus:ring-blue-200"
                                : "border-slate-200 bg-white text-slate-700 focus:border-blue-400 focus:ring-blue-100"
                          }`}
                        />
                      </td>
                    );
                  })}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <div className="flex flex-col gap-3 border-t border-slate-200 bg-slate-50 px-5 py-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" onClick={addRow} className={SMALL_BUTTON} disabled={isSaving}>
            + 회차 추가
          </button>
          <span className="mx-1 h-5 w-px bg-slate-200" aria-hidden />
          <select
            value={newStationId}
            onChange={(event) => setNewStationId(event.target.value)}
            className="rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs text-slate-700"
            disabled={!stations || isSaving}
            aria-label="추가할 정류장"
          >
            <option value="">{stations ? "정류장 열 추가..." : "정류장 불러오는 중..."}</option>
            {availableStations.map((station) => (
              <option key={station.id} value={station.id}>
                {station.name}
              </option>
            ))}
          </select>
          <select
            value={newColumnPosition}
            onChange={(event) => setNewColumnPosition(event.target.value)}
            className="rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs text-slate-700"
            disabled={!newStationId || isSaving}
            aria-label="추가할 위치"
          >
            <option value="0">맨 앞에</option>
            {columns.map((column, index) => (
              <option key={column.station_id} value={index + 1}>
                {column.station_name} 뒤에
              </option>
            ))}
          </select>
          <button type="button" onClick={addColumn} className={SMALL_BUTTON} disabled={!newStationId || isSaving}>
            열 추가
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <span className="text-xs text-slate-600">
            {isDirty
              ? [
                  summary.changedCells ? `수정 ${summary.changedCells}칸` : null,
                  summary.addedRows ? `추가 ${summary.addedRows}회차` : null,
                  summary.deletedRows ? `삭제 ${summary.deletedRows}회차` : null,
                  summary.addedColumns ? `열 추가 ${summary.addedColumns}` : null,
                  summary.deletedColumns ? `열 삭제 ${summary.deletedColumns}` : null,
                ]
                  .filter(Boolean)
                  .join(" · ")
              : "변경 없음"}
            {errorCount > 0 ? (
              <span className="ml-2 font-semibold text-rose-700">
                확인 필요 {errorCount}곳
              </span>
            ) : null}
          </span>
          <button type="button" onClick={cancel} className={SMALL_BUTTON} disabled={isSaving}>
            취소
          </button>
          <button
            type="button"
            onClick={() => void save()}
            disabled={!isDirty || errorCount > 0 || isSaving}
            className="rounded-lg bg-blue-600 px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-blue-700 disabled:bg-blue-300"
          >
            {isSaving ? "저장 중..." : "저장"}
          </button>
        </div>
      </div>
    </div>
  );
}
