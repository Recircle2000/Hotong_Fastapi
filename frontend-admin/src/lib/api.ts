import type {
  AdminAiErrorReport,
  AdminAiErrorReportUpdatePayload,
  AdminAiGuide,
  AdminAiGuideCategory,
  AdminAiGuideMiss,
  AdminAiGuidePayload,
  AdminAiSettingsUpdatePayload,
  AdminAiUsage,
  AdminAppSettings,
  AdminShuttleStation,
  AdminShuttleStationPayload,
  AdminTaxiLocation,
  AdminTaxiLocationPayload,
  AdminTaxiPartyList,
  AdminTaxiReportDetail,
  AdminTaxiReportList,
  AdminTaxiSanction,
  AdminTaxiSanctionList,
  TaxiSanctionLevel,
  TaxiReportStatus,
  EmergencyNotice,
  EmergencyNoticePayload,
  Notice,
  NoticeImage,
  NoticeImageKind,
  NoticePayload,
  ServerVersionInfo,
  SessionResponse,
} from "./types";
import type { ShuttleTimetableSection } from "./shuttleTypes";

const API_BASE = "/api/admin-v2";

type RequestOptions = Omit<RequestInit, "body"> & {
  body?: BodyInit | object;
};

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers = new Headers(options.headers);
  const { body, ...rest } = options;
  const requestInit: RequestInit = {
    ...rest,
    credentials: "include",
    headers,
  };

  if (body !== undefined) {
    if (
      typeof body === "string" ||
      body instanceof FormData ||
      body instanceof Blob
    ) {
      requestInit.body = body;
    } else {
      headers.set("Content-Type", "application/json");
      requestInit.body = JSON.stringify(body);
    }
  }

  headers.set("Accept", "application/json");

  const response = await fetch(`${API_BASE}${path}`, requestInit);
  if (response.status === 204) {
    return undefined as T;
  }

  const contentType = response.headers.get("content-type") ?? "";
  const payload = contentType.includes("application/json")
    ? await response.json()
    : await response.text();

  if (!response.ok) {
    const rawDetail =
      typeof payload === "object" && payload !== null && "detail" in payload
        ? payload.detail
        : null;
    const detail =
      typeof rawDetail === "string"
        ? rawDetail
        : typeof rawDetail === "object" && rawDetail !== null && "message" in rawDetail
          ? String(rawDetail.message)
          : "요청을 처리하지 못했습니다.";
    throw new ApiError(response.status, detail);
  }

  return payload as T;
}

export function loginAdmin(payload: { email: string; password: string }) {
  return apiRequest<SessionResponse>("/auth/login", {
    method: "POST",
    body: payload,
  });
}

export function logoutAdmin() {
  return apiRequest<void>("/auth/logout", {
    method: "POST",
  });
}

export function getSession() {
  return apiRequest<SessionResponse>("/auth/session");
}

export function getNotices() {
  return apiRequest<Notice[]>("/notices");
}

export function createNotice(payload: NoticePayload) {
  return apiRequest<Notice>("/notices", {
    method: "POST",
    body: payload,
  });
}

export function updateNotice(id: number, payload: NoticePayload) {
  return apiRequest<Notice>(`/notices/${id}`, {
    method: "PUT",
    body: payload,
  });
}

export function deleteNotice(id: number) {
  return apiRequest<void>(`/notices/${id}`, {
    method: "DELETE",
  });
}

export function uploadNoticeImage(file: Blob, kind: NoticeImageKind) {
  const form = new FormData();
  form.append("kind", kind);
  form.append("file", file, file instanceof File ? file.name : "image");
  return apiRequest<NoticeImage>("/notice-images", {
    method: "POST",
    body: form,
  });
}

export function getEmergencyNotices() {
  return apiRequest<EmergencyNotice[]>("/emergency-notices");
}

export function createEmergencyNotice(payload: EmergencyNoticePayload) {
  return apiRequest<EmergencyNotice>("/emergency-notices", {
    method: "POST",
    body: payload,
  });
}

export function updateEmergencyNotice(id: number, payload: EmergencyNoticePayload) {
  return apiRequest<EmergencyNotice>(`/emergency-notices/${id}`, {
    method: "PUT",
    body: payload,
  });
}

export function deleteEmergencyNotice(id: number) {
  return apiRequest<void>(`/emergency-notices/${id}`, {
    method: "DELETE",
  });
}

export function getAdminShuttleStations() {
  return apiRequest<AdminShuttleStation[]>("/shuttle-stations");
}

export function createAdminShuttleStation(payload: AdminShuttleStationPayload) {
  return apiRequest<AdminShuttleStation>("/shuttle-stations", {
    method: "POST",
    body: payload,
  });
}

export function updateAdminShuttleStation(
  id: number,
  payload: AdminShuttleStationPayload,
) {
  return apiRequest<AdminShuttleStation>(`/shuttle-stations/${id}`, {
    method: "PUT",
    body: payload,
  });
}

export function deleteAdminShuttleStation(id: number) {
  return apiRequest<void>(`/shuttle-stations/${id}`, {
    method: "DELETE",
  });
}

export function getAdminAppSettings() {
  return apiRequest<AdminAppSettings>("/app-settings");
}

export function updateAdminTaxiEnabled(taxiEnabled: boolean) {
  return apiRequest<AdminAppSettings>("/app-settings", {
    method: "PUT",
    body: { taxi_enabled: taxiEnabled },
  });
}

export function updateAdminWeatherEnabled(weatherEnabled: boolean) {
  return apiRequest<AdminAppSettings>("/app-settings", {
    method: "PUT",
    body: { weather_enabled: weatherEnabled },
  });
}

export function updateAdminAiSettings(payload: AdminAiSettingsUpdatePayload) {
  return apiRequest<AdminAppSettings>("/app-settings", {
    method: "PUT",
    body: payload,
  });
}

export function getAdminAiUsage(yearMonth?: string) {
  const query = yearMonth ? `?year_month=${encodeURIComponent(yearMonth)}` : "";
  return apiRequest<AdminAiUsage>(`/ai/usage${query}`);
}

export function getAdminTaxiLocations() {
  return apiRequest<AdminTaxiLocation[]>("/taxi-locations");
}

export function createAdminTaxiLocation(payload: AdminTaxiLocationPayload) {
  return apiRequest<AdminTaxiLocation>("/taxi-locations", {
    method: "POST",
    body: payload,
  });
}

export function updateAdminTaxiLocation(id: number, payload: AdminTaxiLocationPayload) {
  return apiRequest<AdminTaxiLocation>(`/taxi-locations/${id}`, {
    method: "PUT",
    body: payload,
  });
}

export function deleteAdminTaxiLocation(id: number) {
  return apiRequest<void>(`/taxi-locations/${id}`, { method: "DELETE" });
}

export function getAdminTaxiParties(params: {
  status_filter?: string;
  departure_location_id?: number;
  destination_location_id?: number;
  cursor?: string;
}) {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== "") search.set(key, String(value));
  });
  const query = search.toString();
  return apiRequest<AdminTaxiPartyList>(`/taxi-parties${query ? `?${query}` : ""}`);
}

export function cancelAdminTaxiParty(id: string, reason: string) {
  return apiRequest<{ success: boolean }>(`/taxi-parties/${id}/cancel`, {
    method: "POST",
    body: { reason },
  });
}

export function getAdminTaxiReports(params: {
  status?: TaxiReportStatus;
  target?: string;
  cursor?: string;
}) {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== "") search.set(key, String(value));
  });
  const query = search.toString();
  return apiRequest<AdminTaxiReportList>(`/taxi-reports${query ? `?${query}` : ""}`);
}

export function getAdminTaxiReport(id: number) {
  return apiRequest<AdminTaxiReportDetail>(`/taxi-reports/${id}`);
}

export function updateAdminTaxiReport(
  id: number,
  payload: { status: TaxiReportStatus; admin_note: string | null },
) {
  return apiRequest<AdminTaxiReportDetail>(`/taxi-reports/${id}`, {
    method: "PATCH",
    body: payload,
  });
}

export function createAdminTaxiSanction(
  reportId: number,
  payload: {
    level: TaxiSanctionLevel;
    reason: string;
    admin_note: string | null;
    resolve_pending_reports: boolean;
  },
) {
  return apiRequest<AdminTaxiReportDetail>(`/taxi-reports/${reportId}/sanction`, {
    method: "POST",
    body: payload,
  });
}

export function getAdminTaxiSanctions(params: {
  active?: boolean;
  target?: string;
  cursor?: string;
}) {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== "") search.set(key, String(value));
  });
  const query = search.toString();
  return apiRequest<AdminTaxiSanctionList>(`/taxi-sanctions${query ? `?${query}` : ""}`);
}

export function revokeAdminTaxiSanction(id: number, reason: string) {
  return apiRequest<AdminTaxiSanction>(`/taxi-sanctions/${id}/revoke`, {
    method: "POST",
    body: { reason },
  });
}

export function getAdminShuttleTimetable() {
  return apiRequest<ShuttleTimetableSection[]>("/shuttle-timetable");
}

export function getAdminAiGuides(params?: {
  category?: AdminAiGuideCategory | "all";
  q?: string;
  is_active?: boolean;
}) {
  const search = new URLSearchParams();
  if (params?.category && params.category !== "all") {
    search.set("category", params.category);
  }
  if (params?.q && params.q.trim()) {
    search.set("q", params.q.trim());
  }
  if (params?.is_active !== undefined) {
    search.set("is_active", String(params.is_active));
  }
  const qs = search.toString();
  return apiRequest<AdminAiGuide[]>(`/ai/guides${qs ? `?${qs}` : ""}`);
}

export function createAdminAiGuide(payload: AdminAiGuidePayload) {
  return apiRequest<AdminAiGuide>("/ai/guides", {
    method: "POST",
    body: payload,
  });
}

export function updateAdminAiGuide(id: number, payload: AdminAiGuidePayload) {
  return apiRequest<AdminAiGuide>(`/ai/guides/${id}`, {
    method: "PUT",
    body: payload,
  });
}

export function deleteAdminAiGuide(id: number) {
  return apiRequest<void>(`/ai/guides/${id}`, {
    method: "DELETE",
  });
}

export function getAdminAiGuideMisses() {
  return apiRequest<AdminAiGuideMiss[]>("/ai/guide-misses");
}

export function deleteAdminAiGuideMiss(id: number) {
  return apiRequest<void>(`/ai/guide-misses/${id}`, {
    method: "DELETE",
  });
}

export function getAdminAiErrorReports(params?: {
  status?: string;
  reason?: string;
  limit?: number;
  offset?: number;
}) {
  const search = new URLSearchParams();
  if (params?.status && params.status !== "all") {
    search.set("status", params.status);
  }
  if (params?.reason && params.reason !== "all") {
    search.set("reason", params.reason);
  }
  if (params?.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  if (params?.offset !== undefined) {
    search.set("offset", String(params.offset));
  }
  const qs = search.toString();
  return apiRequest<AdminAiErrorReport[]>(`/ai/reports${qs ? `?${qs}` : ""}`);
}

export function updateAdminAiErrorReport(
  id: number,
  payload: AdminAiErrorReportUpdatePayload
) {
  return apiRequest<AdminAiErrorReport>(`/ai/reports/${id}`, {
    method: "PATCH",
    body: payload,
  });
}

export function deleteAdminAiErrorReport(id: number) {
  return apiRequest<void>(`/ai/reports/${id}`, {
    method: "DELETE",
  });
}

export async function getServerVersion(): Promise<ServerVersionInfo> {
  const response = await fetch("/version", {
    cache: "no-store",
    headers: { Accept: "application/json" },
  });
  if (!response.ok) {
    throw new ApiError(response.status, "서버 버전 정보를 불러오지 못했습니다.");
  }
  return (await response.json()) as ServerVersionInfo;
}
