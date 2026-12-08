export type ShuttleDelayReportType = "ARRIVED" | "NOT_YET" | "PASSED_BY";
export type ShuttleDelayReportMode = "WAITING" | "RIDING";
export type ShuttleRunDelayStatus = "cancelled" | "suspected_cancelled" | "delayed" | "not_yet" | "skipped";
export type ShuttleRunOverrideStatus = "CANCELLED" | "NORMAL";

export interface ShuttleSkippedStop {
  stop_order: number;
  count: number;
  confirmed: boolean;
}

export interface AdminShuttleRun {
  schedule_id: number;
  route_id: number;
  route_name: string;
  start_time: string;
  end_time: string;
  status: ShuttleRunDelayStatus | null;
  delay_minutes: number | null;
  confirmed: boolean;
  reporter_count: number;
  not_yet_count: number;
  cancel_reporter_count: number;
  skipped_stops: ShuttleSkippedStop[];
  override_status: ShuttleRunOverrideStatus | null;
  override_note: string | null;
}

export interface AdminShuttleDelayReport {
  id: number;
  route_id: number;
  route_name: string;
  station_id: number;
  station_name: string;
  report_type: ShuttleDelayReportType;
  mode: ShuttleDelayReportMode;
  observed_at: string;
  // "n분째 안 와요"에서 고른 기다린 시간
  waited_minutes: number | null;
  // 버스는 왔지만 만차라 못 탐
  is_full: boolean;
  hint_schedule_id: number | null;
  matched_schedule_id: number | null;
  matched_start_time: string | null;
  ambiguous: boolean;
  delay_minutes: number | null;
  is_hidden: boolean;
  device_id: number;
  device_label: string;
  device_blocked: boolean;
}

export interface AdminShuttleDelayReportList {
  items: AdminShuttleDelayReport[];
  next_cursor: string | null;
}

export interface ShuttleRouteOption {
  id: number;
  route_name: string;
}
