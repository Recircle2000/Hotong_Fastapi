export interface ShuttleRoute {
  id: number;
  route_name: string;
  direction: string;
}

export interface ShuttleStation {
  id: number;
  name: string;
  latitude: number;
  longitude: number;
  description: string | null;
  image_url: string | null;
}

export interface ShuttleScheduleType {
  schedule_type: string;
  schedule_type_name: string;
  is_activate: boolean;
}

export interface ShuttleSchedule {
  id: number;
  route_id: number;
  schedule_type: string;
  start_time: string;
  end_time: string;
}

export interface ShuttleScheduleStop {
  station_id: number;
  arrival_time: string;
  stop_order: number;
  station_name: string;
}

export interface ShuttleScheduleStopPayload {
  station_id: number;
  arrival_time: string;
  stop_order: number;
}

export interface ShuttleSchedulePayload {
  route_id: number;
  schedule_type: string;
  start_time: string;
  end_time: string;
  stops: ShuttleScheduleStopPayload[];
}

export interface ShuttleScheduleTypePayload {
  schedule_type: string;
  schedule_type_name: string;
  is_activate: boolean;
}

export interface ShuttleScheduleTypeUpdatePayload {
  schedule_type_name: string;
  is_activate: boolean;
}

export interface ShuttleScheduleException {
  id: number;
  start_date: string;
  end_date: string;
  schedule_type: string;
  reason: string | null;
  schedule_type_name: string | null;
  is_activate: boolean;
  include_weekday: boolean;
  include_weekday_friday: boolean;
  include_saturday: boolean;
  include_sunday: boolean;
  include_holiday: boolean;
}

export interface ShuttleScheduleExceptionPayload {
  start_date: string;
  end_date: string;
  schedule_type: string;
  reason: string;
  is_activate: boolean;
  include_weekday: boolean;
  include_weekday_friday: boolean;
  include_saturday: boolean;
  include_sunday: boolean;
  include_holiday: boolean;
}

export interface ShuttleMutationResponse {
  id?: number;
  message: string;
}

export interface ShuttleCacheResponse {
  message: string;
  success?: boolean;
}

export interface ShuttleTimetableStation {
  station_id: number;
  station_name: string;
  stop_order: number;
}

export interface ShuttleTimetableRow {
  number: number;
  schedule_id: number;
  times: string[];
}

export interface ShuttleTimetableRoute {
  route_id: number;
  route_name: string;
  direction: string;
  stations: ShuttleTimetableStation[];
  rows: ShuttleTimetableRow[];
  schedule_count: number;
}

export interface ShuttleTimetableSection {
  anchor_id: string;
  schedule_type: string;
  schedule_type_name: string;
  is_active: boolean;
  /** 요일·공휴일 기본 유형. 시간표 비우기만 되고 유형 삭제는 안 된다. */
  is_base_type: boolean;
  routes: ShuttleTimetableRoute[];
  route_count: number;
  schedule_count: number;
}
