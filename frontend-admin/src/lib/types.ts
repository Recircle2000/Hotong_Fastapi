export type NoticeType = "App" | "update" | "shuttle" | "citybus";

export interface SessionUser {
  id: number;
  email: string;
  is_admin: boolean;
}

export interface SessionResponse {
  authenticated: boolean;
  user: SessionUser;
}

export interface Notice {
  id: number;
  title: string;
  content: string;
  notice_type: NoticeType;
  is_pinned: boolean;
  created_at: string | null;
}

export type NoticeImageKind = "notice" | "emergency";

export interface NoticeImage {
  url: string;
  path: string;
}

export interface NoticePayload {
  title: string;
  content: string;
  notice_type: NoticeType;
  is_pinned: boolean;
}

export type EmergencyNoticeCategory =
  | "shuttle"
  | "asan_citybus"
  | "cheonan_citybus"
  | "subway";

export type EmergencyNoticeStatus = "pending" | "active" | "expired";

export interface EmergencyNotice {
  id: number;
  category: EmergencyNoticeCategory;
  category_label: string;
  title: string;
  content: string;
  created_at: string;
  end_at: string;
  status: EmergencyNoticeStatus;
}

export interface EmergencyNoticePayload {
  category: EmergencyNoticeCategory;
  title: string;
  content: string;
  created_at: string;
  end_at: string;
}

export interface AdminShuttleStation {
  id: number;
  name: string;
  latitude: number;
  longitude: number;
  description: string | null;
  image_url: string | null;
  is_active: boolean;
}

export interface AdminShuttleStationPayload {
  name: string;
  latitude: number;
  longitude: number;
  description: string | null;
  image_url: string | null;
  is_active: boolean;
}

export interface AdminShuttleSkipProneStop {
  route_id: number;
  station_id: number;
  /** KST HH:MM */
  start: string;
  end: string;
}

export interface AdminAppSettings {
  taxi_enabled: boolean;
  taxi_updated_at: string | null;
  shuttle_delay_report_enabled: boolean;
  shuttle_delay_min_reporters: number;
  shuttle_skip_prone_stops: AdminShuttleSkipProneStop[];
  weather_enabled: boolean;
}

export type TaxiLocationCategory = "campus" | "station" | "terminal" | "other";

export interface AdminTaxiLocation {
  id: number;
  name: string;
  category: TaxiLocationCategory;
  sort_order: number;
  is_active: boolean;
}

export interface AdminTaxiLocationPayload {
  name: string;
  category: TaxiLocationCategory;
  sort_order: number;
  is_active: boolean;
}

export interface AdminTaxiParty {
  id: string;
  departure_location_name: string;
  destination_location_name: string;
  departure_summary: string;
  destination_summary: string | null;
  departure_at: string;
  current_members: number;
  max_members: number;
  status: string;
  cancellation_reason: string | null;
  created_at: string;
}

export interface AdminTaxiPartyList {
  items: AdminTaxiParty[];
  next_cursor: string | null;
}

export type TaxiReportReason = "no_show" | "abuse" | "payment" | "other";
export type TaxiReportStatus = "pending" | "resolved" | "dismissed";

export interface AdminTaxiReport {
  id: number;
  reason: TaxiReportReason;
  status: TaxiReportStatus;
  created_at: string;
  reviewed_at: string | null;
  party_id: string | null;
  departure_location_name: string | null;
  destination_location_name: string | null;
  departure_at: string | null;
  target_key: string;
  target_label: string;
  target_stats: { total_reports: number; distinct_reporters: number };
}

export interface AdminTaxiReportList {
  items: AdminTaxiReport[];
  next_cursor: string | null;
}

export interface AdminTaxiReportMessage {
  id: number;
  type: "chat" | "system";
  label: string | null;
  content: string;
  created_at: string;
  is_target: boolean;
}

export type TaxiSanctionLevel = "warning" | "suspend_3d" | "suspend_7d" | "permanent";

export interface AdminTaxiSanction {
  id: number;
  level: TaxiSanctionLevel;
  reason: string;
  admin_note: string | null;
  starts_at: string;
  ends_at: string | null;
  created_at: string;
  acknowledged_at: string | null;
  revoked_at: string | null;
  revoke_reason: string | null;
  is_active: boolean;
  target_key: string;
  report_count: number;
}

export interface AdminTaxiSanctionList {
  items: AdminTaxiSanction[];
  next_cursor: string | null;
}

export interface AdminTaxiReportDetail extends AdminTaxiReport {
  detail: string | null;
  admin_note: string | null;
  reporter_key: string;
  reported_message_id: number | null;
  departure_summary: string | null;
  messages: AdminTaxiReportMessage[];
  evidence_purged: boolean;
  other_reports: AdminTaxiReport[];
  sanction_id: number | null;
  target_sanctions: AdminTaxiSanction[];
  suggested_level: TaxiSanctionLevel;
}
