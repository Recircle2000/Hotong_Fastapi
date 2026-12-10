import { apiRequest } from "./api";

// 시간표 일괄 변경 API. 서버에서 한 트랜잭션으로 처리하고 앱 캐시도 같이 비운다.

export type TimetableClearResult = {
  schedule_type: string;
  route_id: number | null;
  deleted_schedule_count: number;
};

export type ScheduleTypeDeletePreview = {
  schedule_type: string;
  schedule_type_name: string;
  is_active: boolean;
  is_base_type: boolean;
  applied_today: boolean;
  route_count: number;
  schedule_count: number;
  run_override_count: number;
  exception_count: number;
  past_exception_count: number;
  active_exception_count: number;
  upcoming_exception_count: number;
};

export type ScheduleTypeDeleteResult = {
  schedule_type: string;
  deleted_schedule_count: number;
  deleted_exception_count: number;
};

export function clearShuttleTimetable(scheduleType: string, routeId?: number) {
  const query = routeId === undefined ? "" : `?${new URLSearchParams({ route_id: String(routeId) })}`;
  return apiRequest<TimetableClearResult>(
    `/shuttle-timetable/${encodeURIComponent(scheduleType)}${query}`,
    { method: "DELETE" },
  );
}

export function getScheduleTypeDeletePreview(scheduleType: string) {
  return apiRequest<ScheduleTypeDeletePreview>(
    `/shuttle-schedule-types/${encodeURIComponent(scheduleType)}/delete-preview`,
  );
}

export function deleteScheduleTypeCompletely(scheduleType: string) {
  return apiRequest<ScheduleTypeDeleteResult>(
    `/shuttle-schedule-types/${encodeURIComponent(scheduleType)}`,
    { method: "DELETE" },
  );
}

export type TimetableSavePayload = {
  station_ids: number[];
  rows: Array<{ schedule_id: number | null; times: Array<string | null> }>;
  base_schedule_ids: number[];
};

export type TimetableSaveResult = {
  schedule_type: string;
  route_id: number;
  created_count: number;
  updated_count: number;
  deleted_count: number;
  unchanged_count: number;
};

export function saveShuttleRouteTimetable(
  scheduleType: string,
  routeId: number,
  payload: TimetableSavePayload,
) {
  return apiRequest<TimetableSaveResult>(
    `/shuttle-timetable/${encodeURIComponent(scheduleType)}/routes/${routeId}`,
    { method: "PUT", body: payload },
  );
}
