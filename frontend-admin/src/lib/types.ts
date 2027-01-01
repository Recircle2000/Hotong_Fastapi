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

export type AdminAiAppCheckMode = "off" | "monitor" | "enforce";

export interface AdminAppSettings {
  taxi_enabled: boolean;
  taxi_updated_at: string | null;
  shuttle_delay_report_enabled: boolean;
  shuttle_delay_min_reporters: number;
  shuttle_skip_prone_stops: AdminShuttleSkipProneStop[];
  weather_enabled: boolean;
  ai_enabled: boolean;
  ai_monthly_budget_krw: number;
  ai_daily_device_limit: number;
  ai_app_check_mode: AdminAiAppCheckMode;
}

export interface AdminAiSettingsUpdatePayload {
  ai_enabled?: boolean;
  ai_monthly_budget_krw?: number;
  ai_daily_device_limit?: number;
  ai_app_check_mode?: AdminAiAppCheckMode;
}

export interface AdminAiModelUsage {
  model: string;
  question_count: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  estimated_cost_krw: number;
}

export interface AdminAiHandlingCounts {
  sentence: number;
  light: number;
  app: number;
  passed: number;
}

export interface AdminAiUsage {
  year_month: string;
  request_count: number;
  cache_hit_count: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  estimated_cost_krw: number;
  monthly_budget_krw: number;
  remaining_budget_krw: number;
  ai_enabled: boolean;
  ai_app_check_mode: AdminAiAppCheckMode;
  updated_at: string | null;
  /** 이 서버의 Redis 기록. 읽을 수 없으면 null. */
  models: AdminAiModelUsage[] | null;
  handling: AdminAiHandlingCounts | null;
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

export type AdminAiGuideCategory =
  | "shuttle_fare"
  | "boarding_rules"
  | "academic_calendar"
  | "shuttle_policy"
  | "city_bus_guide"
  | "transfer_guide"
  | "app_guide";

export interface AdminAiGuide {
  id: number;
  category: AdminAiGuideCategory;
  title: string;
  keywords: string[];
  content: string;
  is_active: boolean;
  sort_order: number;
  valid_from: string | null;
  valid_until: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AdminAiGuidePayload {
  category: AdminAiGuideCategory;
  title: string;
  keywords: string[];
  content: string;
  is_active: boolean;
  sort_order: number;
  valid_from: string | null;
  valid_until: string | null;
}

export interface AdminAiGuideMiss {
  id: number;
  query: string;
  topic: AdminAiGuideCategory | null;
  count: number;
  first_seen_at: string;
  last_seen_at: string;
}

export type AdminAiErrorReportStatus = "open" | "resolved" | "dismissed";

export type AdminAiErrorReportReason =
  | "wrong_timetable"
  | "misunderstood"
  | "wrong_guide"
  | "other";

export interface AdminAiErrorReportHistoryItem {
  role: "user" | "assistant";
  text: string;
}

export interface AdminAiErrorReportStepItem {
  id: string;
  label: string;
  status: string;
  detail?: string | null;
  elapsed_ms?: number | null;
  is_tool?: boolean;
}

export interface AdminAiErrorReportCardItem {
  type: string;
  title: string;
  subtitle?: string | null;
}

export interface AdminAiErrorReport {
  id: number;
  reason: AdminAiErrorReportReason | string;
  comment: string | null;
  user_message: string;
  ai_answer: string;
  history: AdminAiErrorReportHistoryItem[];
  steps: AdminAiErrorReportStepItem[];
  cards: AdminAiErrorReportCardItem[];
  campus: string | null;
  app_version: string | null;
  platform: string | null;
  status: AdminAiErrorReportStatus;
  admin_note: string | null;
  created_at: string;
  reviewed_at: string | null;
}

export interface AdminAiErrorReportUpdatePayload {
  status?: AdminAiErrorReportStatus;
  admin_note?: string | null;
}

export interface ServerVersionInfo {
  version: string;
  build_number: number;
  full_version: string;
  git_sha: string;
  built_at: string;
}
