from typing import Literal

from pydantic import BaseModel, Field


class Device(BaseModel):
    device_id: str
    label: str


class PublicConfig(BaseModel):
    revision: int
    account_number: str | None
    active_device_id: str | None
    has_api_key: bool
    polling_enabled: bool
    poll_interval_seconds: int
    display_timezone: str
    updated_at_us: int
    thresholds_w: list[int]
    devices: list[Device]
    home_assistant_url: str | None
    home_assistant_entity: str | None
    home_assistant_enabled: bool
    has_home_assistant_token: bool
    tariff_pricing_enabled: bool
    ev_savings_from: str | None = None
    foxess_serial: str | None
    foxess_enabled: bool
    has_foxess_api_key: bool


class AuthState(BaseModel):
    authenticated: bool
    authentication_required: bool
    csrf_token: str


class Connectivity(BaseModel):
    ok: bool
    authenticated: bool
    device_accessible: bool
    selection_required: bool
    telemetry_available: bool
    latest_read_at: str | None
    latency_ms: int
    devices: list[Device]
    warnings: list[str]


class Health(BaseModel):
    polling_state: Literal[
        "stopped", "running", "backoff", "auth_error", "configuration_error", "storage_paused"
    ]
    telemetry_state: Literal["missing", "fresh", "stale"]
    storage_state: Literal["ok", "error", "paused"]
    last_success_at: str | None
    last_attempt_at: str | None
    last_stored_at: str | None
    last_read_at: str | None
    next_attempt_at: str | None
    consecutive_failures: int
    error_code: str | None
    recovery_incomplete: bool
    disk_free_bytes: int | None
    database_bytes: int | None
    low_disk: bool
    storage_budget_bytes: int
    storage_paused: bool
    maintenance_error: str | None
    last_maintenance_at: str | None
    recovery_state: Literal["idle", "pending", "complete", "paused"]
    recovery_active: bool
    recovery_pending: bool
    recovery_cursor_at: str | None
    recovery_target_at: str | None
    recovery_last_progress_at: str | None
    recovery_gap_count: int
    recovery_error: str | None


class LiveReading(BaseModel):
    read_at: str
    demand_w: float | None
    import_demand_w: float | None
    consumption_kwh: float | None
    quality: str


class ChargeWindow(BaseModel):
    start: str
    end: str


class ChargerStatus(BaseModel):
    status: (
        Literal["unplugged", "plugged_in", "charging", "paused", "finished", "pending_approval"]
        | None
    )
    windows: list[ChargeWindow] | None
    checked_at: str
    error_code: str | None


class HomeAssistantHealth(BaseModel):
    state: str
    last_success_at: str | None
    reported_at: str | None
    power_w: float | None
    error_code: str | None
    next_attempt_at: str | None
    recovery_cursor_at: str | None
    charger: ChargerStatus | None = None


class HomeAssistantConnectivity(BaseModel):
    power_w: float | None
    reported_at: str
    fresh: bool
    history_available: bool
    warnings: list[str]


class Snapshot(BaseModel):
    device_id: str | None
    data_version: int
    reading: LiveReading | None
    health: Health
    home_assistant: HomeAssistantHealth | None = None


class Method(BaseModel):
    power_basis: str
    source_grouping: str
    integration: str
    max_gap_seconds: int
    algorithm_version: int


class Metrics(BaseModel):
    requested_seconds: float
    observed_seconds: float
    coverage_pct: float
    import_energy_kwh: float | None
    sample_count: int
    invalid_sample_count: int
    sampled_peak_w: float | None
    sampled_peak_at: str | None


class TimeRange(BaseModel):
    from_: str = Field(alias="from")
    to: str


class DailyMetrics(Metrics, TimeRange):
    date: str


class Threshold(BaseModel):
    threshold_w: int
    seconds_above: float
    time_above_pct: float | None
    energy_when_above_kwh: float | None
    excess_energy_kwh: float | None


class PeakThreshold(BaseModel):
    threshold_w: int
    seconds_above: float | None
    time_above_pct: float | None
    energy_when_above_kwh: float | None
    excess_energy_kwh: float | None


class PricingEstimate(BaseModel):
    enabled: bool
    available: bool
    energy_when_above_gbp: float | None
    excess_energy_gbp: float | None
    price_coverage_pct: float | None
    priced_seconds_above: float
    fetched_at: str | None
    warning: str
    pricing_revision: str | None = None


class DailyPeakMetrics(DailyMetrics):
    pricing: PricingEstimate
    peak_pricing: PricingEstimate


class TariffPrice(TimeRange):
    pence_per_kwh: float
    band: str


class TariffStatus(BaseModel):
    enabled: bool
    state: str
    error_code: str | None
    fetched_at: str | None
    from_: str | None = Field(alias="from")
    to: str | None
    tariff_name: str | None
    tariff_code: str | None
    schedule: str | None
    rates: list[TariffPrice]
    warnings: list[str]
    pricing_revision: str | None = None
    adjustment_enabled: bool = False
    ev_coverage_pct: float | None = None
    charging: list[TimeRange] = Field(default_factory=list)
    unresolved: list[TimeRange] = Field(default_factory=list)


class RecoveryStatus(TimeRange):
    device_id: str
    state: Literal["pending"]


class Summary(Metrics, TimeRange):
    device_id: str
    data_version: int
    timezone: str
    thresholds: list[Threshold]
    peak_thresholds: list[PeakThreshold]
    daily_peaks: list[DailyMetrics]
    method: Method
    warnings: list[str]
    pricing: PricingEstimate
    peak_pricing: PricingEstimate


class DailyPeaks(TimeRange):
    device_id: str
    timezone: str
    daily_peaks: list[DailyPeakMetrics]
    warnings: list[str]


class HistorySeries(BaseModel):
    bucket_start_epoch_s: list[float]
    bucket_end_epoch_s: list[float]
    mean_import_w: list[float | None]
    sampled_peak_w: list[float | None]
    peak_at_epoch_s: list[float | None]
    rolling_15m_w: list[float | None]
    observed_seconds: list[float]
    coverage_pct: list[float]
    rolling_15m_coverage_pct: list[float]
    mean_ev_w: list[float | None]
    ev_coverage_pct: list[float]


class History(TimeRange):
    device_id: str
    data_version: int
    interval_seconds: int
    bucket_alignment: str
    rolling_evaluation: str
    series: HistorySeries
    method: Method
    warnings: list[str]


class DayCoverage(BaseModel):
    meter_seconds: float
    ev_seconds: float | None
    joint_seconds: float | None
    adjusted_seconds: float | None


class DayEvent(TimeRange):
    kind: Literal["meter_gap", "ev_gap", "ev_transition", "exceedance"]
    peak_w: int | None


class DayAnalysis(TimeRange):
    date: str
    today: str
    timezone: str
    calendar_to: str
    partial: bool
    device_id: str
    data_version: int
    config_revision: int
    ev_savings_from: str | None
    exclude_ev: bool
    ev_unavailable_reason: str | None
    grid: Summary
    adjusted: Summary | None
    history: History
    grid_history: History | None
    tariff: TariffStatus
    charging: list[TimeRange]
    meter_gaps: list[TimeRange]
    transition_gaps: list[TimeRange]
    coverage: DayCoverage
    peak_overlaps_ev: bool | None
    events: list[DayEvent]
    event_count: int
    raw_available: bool
    recovery_available: bool
    warnings: list[str]
