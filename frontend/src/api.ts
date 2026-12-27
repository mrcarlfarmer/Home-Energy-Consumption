export interface Device { device_id: string; label: string }
export interface ExportReport {
  date: string; timezone: string; available_slots: number; expected_slots: number;
  energy_kwh: number | null; value_gbp: number | null; pricing_error: boolean;
  slots: { from: string; to: string; energy_kwh: number; rate_pence_per_kwh: number | null; value_gbp: number | null }[];
}
export interface ExportHistory {
  from: string; to: string;
  slots: { from: string; to: string; energy_kwh: number }[];
}
export interface Config {
  revision: number; account_number: string | null; active_device_id: string | null;
  has_api_key: boolean; polling_enabled: boolean; poll_interval_seconds: number;
  display_timezone: string; devices: Device[];
  home_assistant_url: string | null; home_assistant_entity: string | null;
  home_assistant_enabled: boolean; has_home_assistant_token: boolean;
  tariff_pricing_enabled: boolean;
  ev_savings_from: string | null;
  foxess_serial: string | null; foxess_enabled: boolean; has_foxess_api_key: boolean;
}
export interface TariffStatus {
  enabled: boolean; state: string; error_code: string | null;
  fetched_at: string | null; from: string | null; to: string | null;
  tariff_name: string | null; tariff_code: string | null; schedule: string | null;
  rates: { from: string; to: string; pence_per_kwh: number; band: string }[];
  warnings: string[];
  pricing_revision: string | null;
  adjustment_enabled: boolean;
  ev_coverage_pct: number | null;
  charging: { from: string; to: string }[];
  unresolved: { from: string; to: string }[];
}
export interface RecoveryStatus {
  device_id: string; from: string; to: string; state: "pending";
}
export interface BatteryReading {
  read_at: string; soc_pct: number | null; charge_w: number | null;
  discharge_w: number | null; export_w: number | null; import_w: number | null;
}
export interface BatteryRecovery {
  state: "pending" | "paused" | "complete"; from: string; cursor: string; to: string;
  samples_received: number; empty_windows: number; expired: boolean;
  error_code: string | null; retry_at: string | null; last_attempt_at: string | null;
  worker_error: string | null;
}
export interface EVRecovery {
  state: "pending" | "paused" | "complete"; from: string; cursor: string; to: string;
  incomplete_windows: number; expired: boolean; error_code: string | null;
  retry_at: string | null; worker_error: string | null;
}
export interface BatteryData {
  enabled: boolean; config_revision: number;
  health: { state: string; error_code: string | null; reported_at: string | null };
  from: string; to: string; retained_from: string; truncated: boolean;
  latest: BatteryReading | null; readings: BatteryReading[]; recovery: BatteryRecovery | null;
}
export type BatterySavings =
  | { configured: false }
  | { configured: true; available: false; warning: string; investment_gbp: number; opening_gbp: number; from: string;
      start_date: string; capacity_kwh: number | null; efficiency_pct: number | null; include_export: boolean }
  | { configured: true; available: boolean; from: string; to: string; investment_gbp: number;
      opening_gbp: number; charge_kwh: number; discharge_kwh: number;
      charge_cost_gbp: number | null; avoided_cost_gbp: number | null;
      export_kwh: number | null; export_value_gbp: number | null; export_charge_cost_gbp: number;
      export_available_slots: number; export_priced_slots: number; export_expected_slots: number;
      export_incomplete: boolean; export_error: string | null; export_last_success: string | null;
      tracked_savings_gbp: number | null; total_savings_gbp: number | null; roi_pct: number | null;
      remaining_gbp: number | null; payback_days: number | null; breakeven_at: string | null;
      forecast_note: string | null;
      coverage_pct: number; price_coverage_pct: number; attribution_incomplete: boolean;
      start_date: string; capacity_kwh: number; efficiency_pct: number; include_export: boolean };
export interface ChargerStatus {
  status: "unplugged" | "plugged_in" | "charging" | "paused" | "finished" | "pending_approval" | null;
  windows: { start: string; end: string }[] | null;
  checked_at: string;
  error_code: string | null;
}
export interface Snapshot {
  device_id: string | null; data_version: number;
  reading: { read_at: string; demand_w: number | null; import_demand_w: number | null } | null;
  health: {
    polling_state: string; telemetry_state: string; storage_state: string;
    error_code: string | null; last_success_at: string | null; next_attempt_at: string | null;
    last_attempt_at: string | null; last_stored_at: string | null;
    recovery_incomplete: boolean;
    low_disk: boolean;
    database_bytes: number | null; disk_free_bytes: number | null;
    storage_budget_bytes: number; storage_paused: boolean;
    maintenance_error: string | null; last_maintenance_at: string | null;
    recovery_state: "idle" | "pending" | "complete" | "paused"; recovery_active: boolean;
    recovery_pending: boolean; recovery_cursor_at: string | null;
    recovery_target_at: string | null; recovery_gap_count: number;
    recovery_last_progress_at: string | null;
    recovery_error: string | null;
  };
  home_assistant?: {
    state: string; power_w: number | null; reported_at: string | null;
    last_success_at: string | null; error_code: string | null;
    next_attempt_at: string | null; recovery_cursor_at: string | null;
    charger?: ChargerStatus | null;
  } | null;
}
export interface Metrics {
  coverage_pct: number; observed_seconds: number; requested_seconds: number;
  import_energy_kwh: number | null; sampled_peak_w: number | null; sampled_peak_at: string | null;
}
export interface StorageStatus {
  policy: { raw_days: number; five_minute_days: number; daily_days: number; recovery_days: number };
  retention: { raw_before_us: number; five_before_us: number; archive_timezone: string | null } | null;
}
export interface PricingEstimate {
  enabled: boolean; available: boolean;
  energy_when_above_gbp: number | null; excess_energy_gbp: number | null;
  price_coverage_pct: number | null; priced_seconds_above: number;
  fetched_at: string | null; warning: string;
  pricing_revision: string | null;
}
export interface Summary extends Metrics {
  device_id: string;
  data_version: number;
  warnings: string[];
  from: string; to: string;
  method: { power_basis: string };
  thresholds: {
    threshold_w: number; seconds_above: number; time_above_pct: number | null;
    energy_when_above_kwh: number | null; excess_energy_kwh: number | null;
  }[];
  peak_thresholds: {
    threshold_w: number; seconds_above: number | null; time_above_pct: number | null;
    energy_when_above_kwh: number | null; excess_energy_kwh: number | null;
  }[];
  daily_peaks: (Metrics & { date: string })[];
  pricing: PricingEstimate;
  peak_pricing: PricingEstimate;
}
export interface DailyPeaks {
  timezone: string; from: string; to: string; warnings: string[];
  daily_peaks: (Metrics & { date: string; pricing: PricingEstimate; peak_pricing: PricingEstimate })[];
}
export interface History {
  from: string; to: string;
  data_version: number;
  interval_seconds: number;
  bucket_alignment: string; warnings: string[];
  method: { power_basis: string };
  series: {
    bucket_start_epoch_s: number[]; bucket_end_epoch_s: number[];
    mean_import_w: (number | null)[]; sampled_peak_w: (number | null)[];
    peak_at_epoch_s: (number | null)[]; rolling_15m_w: (number | null)[];
    coverage_pct: number[]; rolling_15m_coverage_pct: number[];
    mean_ev_w: (number | null)[]; ev_coverage_pct: number[];
  };
}
export interface DayEvent {
  kind: "meter_gap" | "ev_gap" | "ev_transition" | "exceedance";
  from: string; to: string; peak_w: number | null;
}
export interface DayAnalysis {
  date: string; today: string; timezone: string;
  from: string; to: string; calendar_to: string; partial: boolean;
  device_id: string; data_version: number; config_revision: number;
  ev_savings_from: string | null;
  exclude_ev: boolean; ev_unavailable_reason: string | null;
  grid: Summary; adjusted: Summary | null;
  history: History; grid_history: History | null; tariff: TariffStatus;
  charging: { from: string; to: string }[];
  meter_gaps: { from: string; to: string }[];
  transition_gaps: { from: string; to: string }[];
  coverage: { meter_seconds: number; ev_seconds: number | null; joint_seconds: number | null; adjusted_seconds: number | null };
  peak_overlaps_ev: boolean | null;
  events: DayEvent[]; event_count: number;
  raw_available: boolean; recovery_available: boolean; warnings: string[];
}
export class ApiError extends Error {
  constructor(message: string, public status: number) { super(message); }
}
let csrf = "";
export let authenticationRequired = true;
export async function api<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    credentials: "same-origin", signal,
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) {
    const retry = response.headers.get("Retry-After");
    throw new ApiError(`${data.detail ?? "Request failed"}${retry ? ` (retry in ${retry}s)` : ""}`, response.status);
  }
  return data as T;
}
export async function session(password?: string, username?: string): Promise<void> {
  const result = await api<{ csrf_token: string; authentication_required: boolean }>(
    password === undefined ? "/api/auth/session" : "/api/auth/login",
    password === undefined ? undefined : { username, password },
  );
  csrf = result.csrf_token;
  authenticationRequired = result.authentication_required;
}
