import { apiRequest } from "./api";

export type HolidaySource = "kasi" | "manual";

export type AdminHoliday = {
  id: number;
  date: string;
  name: string;
  source: HolidaySource;
  is_active: boolean;
  schedule_type: string | null;
  schedule_type_name: string | null;
};

export type AdminHolidaySyncResult = {
  year: number;
  added: number;
  updated: number;
  removed: number;
};

const BASE = "/holidays";

export function getAdminHolidays(year: number) {
  return apiRequest<AdminHoliday[]>(`${BASE}?${new URLSearchParams({ year: String(year) })}`);
}

export function createAdminHoliday(date: string, name: string) {
  return apiRequest<AdminHoliday>(BASE, { method: "POST", body: { date, name } });
}

export function setAdminHolidayActive(holidayId: number, isActive: boolean) {
  return apiRequest<AdminHoliday>(`${BASE}/${holidayId}`, { method: "PATCH", body: { is_active: isActive } });
}

export function deleteAdminHoliday(holidayId: number) {
  return apiRequest<void>(`${BASE}/${holidayId}`, { method: "DELETE" });
}

export function syncAdminHolidays(year: number) {
  return apiRequest<AdminHolidaySyncResult>(`${BASE}/sync?${new URLSearchParams({ year: String(year) })}`, {
    method: "POST",
  });
}
