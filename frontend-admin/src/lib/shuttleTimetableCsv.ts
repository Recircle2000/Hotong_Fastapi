import { csvRowsToText, toCsvRows } from "./shuttlePaste";
import type { ShuttleTimetableRoute, ShuttleTimetableSection } from "./shuttleTypes";

// 전체 시간표 화면의 표를 CSV 등록 형식으로 내보낸다. 이 파일을 다시 올리면 그대로 등록된다.
// 노선마다 블록 하나: routeID 행, 사람이 읽는 노선·정류장 이름 행, stationID 행, 회차 행.

function routeBlock(scheduleType: string, scheduleTypeName: string, route: ShuttleTimetableRoute) {
  const grid = route.rows.map((row) => row.times.map((time) => (time === "—" ? "" : time)));
  const [routeRow, , stationRow, ...timeRows] = toCsvRows(
    route.route_id,
    scheduleType,
    route.stations.map((station) => station.station_id),
    grid,
  );
  return [
    routeRow,
    ["노선", `${route.route_name} (${route.direction})`, "", "유형", scheduleTypeName],
    ["stationName", ...route.stations.map((station) => station.station_name)],
    stationRow,
    ...timeRows,
    [""],
  ];
}

export function timetableSectionToCsv(section: ShuttleTimetableSection, routeId?: number) {
  const routes =
    routeId === undefined
      ? section.routes
      : section.routes.filter((route) => route.route_id === routeId);
  const rows = routes.flatMap((route) =>
    routeBlock(section.schedule_type, section.schedule_type_name, route),
  );
  return csvRowsToText(rows);
}

function today() {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}`;
}

export function downloadTimetableCsv(section: ShuttleTimetableSection, routeId?: number) {
  const route = section.routes.find((item) => item.route_id === routeId);
  const label = route ? `${section.schedule_type_name}-${route.route_name}` : section.schedule_type_name;
  // 엑셀에서 한글이 깨지지 않도록 BOM을 붙인다. 다시 올릴 때 브라우저가 BOM을 떼고 읽는다.
  const blob = new Blob(["﻿", timetableSectionToCsv(section, routeId)], {
    type: "text/csv;charset=utf-8",
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `셔틀시간표-${label}-${today()}.csv`;
  link.click();
  URL.revokeObjectURL(url);
}
