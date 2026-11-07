import { ApiError, apiRequest } from "./api";
import type {
  AdminShuttleDelayReportList,
  AdminShuttleRun,
  ShuttleRouteOption,
  ShuttleRunOverrideStatus,
} from "./shuttleDelayTypes";
import type { AdminAppSettings, AdminShuttleSkipProneStop } from "./types";

const BASE = "/shuttle-delays";

export function getAdminShuttleRuns(date: string) {
  return apiRequest<AdminShuttleRun[]>(`${BASE}/runs?${new URLSearchParams({ date })}`);
}

export function setAdminShuttleRunOverride(
  scheduleId: number,
  date: string,
  status: ShuttleRunOverrideStatus | null,
  note: string | null,
) {
  return apiRequest<AdminShuttleRun[]>(`${BASE}/runs/${scheduleId}/override`, {
    method: "PUT",
    body: { date, status, note },
  });
}

export function getAdminShuttleDelayReports(date: string, cursor?: string | null) {
  const params = new URLSearchParams({ date, limit: "100" });
  if (cursor) params.set("cursor", cursor);
  return apiRequest<AdminShuttleDelayReportList>(`${BASE}/reports?${params}`);
}

export function setAdminShuttleDelayReportHidden(reportId: number, isHidden: boolean) {
  return apiRequest<void>(`${BASE}/reports/${reportId}`, { method: "PATCH", body: { is_hidden: isHidden } });
}

export function blockAdminShuttleDevice(deviceId: number, reason: string | null) {
  return apiRequest<void>(`${BASE}/devices/${deviceId}/block`, { method: "POST", body: { reason } });
}

export function unblockAdminShuttleDevice(deviceId: number) {
  return apiRequest<void>(`${BASE}/devices/${deviceId}/unblock`, { method: "POST" });
}

export function updateShuttleDelaySettings(payload: {
  shuttle_delay_report_enabled?: boolean;
  shuttle_delay_min_reporters?: number;
  shuttle_skip_prone_stops?: AdminShuttleSkipProneStop[];
}) {
  return apiRequest<AdminAppSettings>("/app-settings", { method: "PUT", body: payload });
}

/** 노선 목록은 공개 셔틀 API에서 읽는다. */
export async function getShuttleRouteOptions(): Promise<ShuttleRouteOption[]> {
  const response = await fetch("/shuttle/routes", { credentials: "include" });
  if (!response.ok) throw new ApiError(response.status, "노선 목록을 불러오지 못했습니다.");
  return (await response.json()) as ShuttleRouteOption[];
}
