import { api, ApiError, authenticationRequired, BatteryData, BatteryRecovery, BatterySavings, Config, DailyPeaks, Device, EVRecovery, ExportHistory, ExportReport, History, RecoveryStatus, session, Snapshot, StorageStatus, Summary, TariffStatus } from "./api";
import { DemandChart } from "./charts";
import { DailyPage, dayLink } from "./daily";
import "./styles.css";

declare const __APP_VERSION__: string;
const [buildNumber, buildRevision, buildDirty] = __APP_VERSION__.split("-");
const versionMarkup = `<p class="app-version" aria-label="Application version">Build ${buildNumber} (${buildRevision}${buildDirty ? ", uncommitted changes" : ""})</p>`;
const root = document.querySelector<HTMLDivElement>("#app")!;
const transportNotice = location.protocol === "http:"
  ? "HTTP connection: data and API-key entry are not encrypted in transit. Use a trusted LAN only."
  : "";
let config: Config;
let stream: EventSource | undefined;
let chart: DemandChart | undefined;
let pending: AbortController | undefined;
let exportPending: AbortController | undefined;
let lastRefresh = 0;
let lastVersion = -1;
let selectedMinutes = 1440;
let generation = 0;
let recoveryRange: { from: string; to: string; device_id: string } | undefined;
let recoveryBusy = false;
let recoveryPending = false;
let recoveryHealth: Snapshot["health"] | undefined;
let recoveryConnected = false;
let recoveryRequestError = "";
let batteryRecovery: BatteryRecovery | null = null;
let batteryRecoveryBusy = false;
let batteryStatusReady = false;
let batteryRequestError = "";
let batteryRequestId = 0;
let batterySavingsRequestId = 0;
let exportRequestId = 0;
let batterySavingsFormDirty = false;
let batteryPollTimer: number | undefined;
let evRecovery: EVRecovery | null = null;
let evRecoveryBusy = false;
let evStatusReady = false;
let evRecoveryError = "";
let evRequestId = 0;
let evConfigEpoch = 0;
let evPollTimer: number | undefined;
let viewRange = { from: new Date(), to: new Date() };
let followLatest = true;
let autoRefresh = true;
let pendingAutomatic = false;
let analysisDirty = false;
let dailyPage: DailyPage | undefined;
let dailyVisible = false;
let overviewScroll = 0;
let overviewInterrupted = false;
let overviewLoaded = false;

const NET_DEMAND_DEADBAND_W = 40;

type Theme = "light" | "dark";
const THEME_STORAGE_KEY = "home-energy-theme";
function currentTheme(): Theme {
  try { return localStorage.getItem(THEME_STORAGE_KEY) === "dark" ? "dark" : "light"; }
  catch { return "light"; }
}
function applyTheme(theme: Theme): void {
  document.documentElement.dataset.theme = theme;
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (meta) meta.content = theme === "dark" ? "#0D0F12" : "#F5F6F8";
  const toggle = document.getElementById("theme-toggle");
  if (toggle) toggle.setAttribute("aria-checked", String(theme === "dark"));
}
function themeSwitchMarkup(): string {
  const dark = currentTheme() === "dark";
  return `<button id="theme-toggle" class="theme-switch" type="button" role="switch" aria-checked="${dark}" aria-label="Dark mode"><span class="theme-switch-track" aria-hidden="true"><span class="theme-switch-thumb"></span></span><span>Dark mode</span></button>`;
}
function bindThemeToggle(): void {
  const toggle = document.getElementById("theme-toggle");
  if (!toggle) return;
  toggle.onclick = () => {
    const next: Theme = currentTheme() === "dark" ? "light" : "dark";
    try { localStorage.setItem(THEME_STORAGE_KEY, next); } catch {}
    applyTheme(next);
    chart?.redraw();
    dailyPage?.redrawChart();
  };
}
applyTheme(currentTheme());

function fillRecovery(): void {
  element<HTMLButtonElement>("recover-history").disabled = recoveryBusy || !config.polling_enabled
    || !recoveryRange || recoveryRange.device_id !== config.active_device_id;
  text("recovery-help", !config.polling_enabled
    ? "Enable meter polling to recover missing historical readings. This button never starts polling."
    : !recoveryRange || recoveryRange.device_id !== config.active_device_id
      ? "Select the active meter and a range within retained raw history (at most 31 days) to recover readings."
      : "Retries missing Octopus readings in this range, excluding the newest three minutes. Live collection continues. Older data may be unavailable; missing Ohme history is not recovered here.");
  showEVRecovery();
}

type RecoveryDisplayState = "idle" | "requesting" | "queued" | "running" | "waiting" | "paused" | "complete" | "incomplete" | "error" | "disconnected";
function showRecovery(state: RecoveryDisplayState, message: string, active = ["requesting", "queued", "running", "waiting"].includes(state)): void {
  const labels: Record<RecoveryDisplayState, string> = {
    idle: "", requesting: "Requesting recovery", queued: "Recovery queued",
    running: "Checking missing readings", waiting: "Waiting to continue recovery",
    paused: "Recovery paused", complete: "Recovery complete",
    incomplete: "Recovery finished with gaps", error: "Recovery request failed",
    disconnected: "Recovery status unavailable",
  };
  const busy = ["requesting", "queued", "running", "waiting"].includes(state);
  const feedback = element("recovery-feedback");
  feedback.hidden = state === "idle";
  feedback.dataset.state = state;
  element("recovery-spinner").hidden = !active;
  element("recover-history").setAttribute("aria-busy", String(busy));
  text("recovery-state", labels[state]);
  text("recovery-status", message);
}
function updateRecovery(health: Snapshot["health"]): void {
  const details = [
    health.recovery_cursor_at ? `Recovery cursor: ${new Date(health.recovery_cursor_at).toLocaleString()}.` : "",
    health.recovery_target_at ? `Target: ${new Date(health.recovery_target_at).toLocaleString()}.` : "",
    health.recovery_last_progress_at ? `Last recovery progress: ${new Date(health.recovery_last_progress_at).toLocaleString()}.` : "",
    recoveryRequestError ? `Recovery request error: ${recoveryRequestError}` : "",
  ];
  if (health.recovery_pending && health.recovery_cursor_at && health.recovery_target_at) {
    const remaining = Math.max(0, (new Date(health.recovery_target_at).getTime() - new Date(health.recovery_cursor_at).getTime()) / 1000);
    details.push(`${number(Math.ceil(remaining / 900), 0)} fifteen-minute windows remain to check. Live collection continues during recovery.`);
  }
  const show = (state: RecoveryDisplayState, message: string, active?: boolean) => showRecovery(state, [message, ...details].filter(Boolean).join(" "), active);
  if (health.recovery_error || health.recovery_state === "paused") {
    show("paused", `${health.recovery_error?.replaceAll("_", " ") ?? "Historical recovery is paused"}. Correct settings or request another recovery pass.`);
  } else if (health.recovery_pending) {
    if (health.storage_paused || health.storage_state !== "ok" || health.polling_state === "storage_paused") {
      show("paused", "Recovery cannot continue while storage is paused or unavailable. Check Collection health and restore storage capacity.");
    } else if (health.polling_state === "stopped") {
      show("paused", config.polling_enabled
        ? "Polling is enabled, but the collector is stopped. Recovery cannot advance. Check Collection health; restart the service if the collector stays stopped."
        : "Recovery is waiting for meter polling to be enabled. Start polling to continue; queued history is retained.");
    } else if (["auth_error", "configuration_error"].includes(health.polling_state)) {
      show("paused", `Recovery cannot continue: ${(health.error_code ?? health.polling_state).replaceAll("_", " ")}. Correct the saved connection settings.`);
    } else if (health.polling_state === "backoff") {
      show("waiting", [
        `Recovery will retry after an upstream error: ${(health.error_code ?? "temporary upstream error").replaceAll("_", " ")}.`,
        health.next_attempt_at ? `Next collection attempt: ${new Date(health.next_attempt_at).toLocaleTimeString()}.` : "",
      ].filter(Boolean).join(" "), false);
    } else if (health.recovery_active) {
      show("running", "Active-meter recovery is fetching or processing historical readings.");
    } else {
      show(health.recovery_last_progress_at ? "waiting" : "queued",
        "Active-meter recovery is queued between collection requests. It has not finished.");
    }
  } else if (health.recovery_state === "complete") {
    show(health.recovery_gap_count ? "incomplete" : "complete", health.recovery_gap_count
      ? `The recovery pass finished, but ${number(health.recovery_gap_count, 0)} historical windows still contain missing or unavailable samples. No gaps are filled with invented data. Check Collection health; you can retry missing readings later.`
      : "The recovery pass finished with no recorded unresolved windows.");
  } else if (recoveryRequestError) {
    showRecovery("error", recoveryRequestError);
  } else {
    showRecovery("idle", "");
  }
}

function element<T extends HTMLElement = HTMLElement>(id: string): T {
  const found = document.getElementById(id);
  if (!found) throw new Error(`Missing UI element: ${id}`);
  return found as T;
}
function text(id: string, value: string): void { element(id).textContent = value; }
function number(value: number | null, digits = 2): string {
  return value === null ? "Unavailable" : value.toLocaleString(undefined, { maximumFractionDigits: digits });
}
function money(value: number | null): string {
  return value === null ? "Unavailable" : new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" }).format(value);
}
function exportMoney(value: number | null): string {
  return value === null ? "Unavailable" : new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP", minimumFractionDigits: 2, maximumFractionDigits: 6 }).format(value);
}
async function loadExport(): Promise<void> {
  const current = generation;
  const request = ++exportRequestId;
  const button = element<HTMLButtonElement>("export-refresh");
  button.disabled = true;
  text("export-status", "Loading supplier readings...");
  text("export-energy", "Unavailable");
  text("export-value", "Unavailable");
  element("export-slots").replaceChildren();
  try {
    const date = element<HTMLInputElement>("export-date").value;
    const report = await api<ExportReport>(`/api/export/today${date ? `?date=${encodeURIComponent(date)}` : ""}`);
    if (current !== generation || request !== exportRequestId) return;
    element<HTMLInputElement>("export-date").value = report.date;
    text("export-energy", report.available_slots ? `${number(report.energy_kwh, 3)} kWh` : "Unavailable");
    text("export-value", exportMoney(report.value_gbp));
    text("export-status", `${report.date} (${report.timezone}): ${report.available_slots} of ${report.expected_slots} completed half-hours reported. Totals cover reported slots only.${report.pricing_error ? " Export rates are unavailable." : ""}`);
    const table = element<HTMLTableSectionElement>("export-slots");
    const time = new Intl.DateTimeFormat(undefined, { timeZone: report.timezone, hour: "2-digit", minute: "2-digit", timeZoneName: "short" });
    for (const slot of report.slots) {
      const row = table.insertRow();
      for (const cell of [
        `${time.format(new Date(slot.from))} - ${time.format(new Date(slot.to))}`,
        `${number(slot.energy_kwh, 3)} kWh`,
        slot.rate_pence_per_kwh === null ? "Unavailable" : `${number(slot.rate_pence_per_kwh, 5)} p/kWh`,
        exportMoney(slot.value_gbp),
      ]) row.insertCell().textContent = cell;
    }
  } catch (error) {
    if (current === generation && request === exportRequestId) text("export-status", `Export data unavailable: ${error instanceof Error ? error.message : "Request failed"}`);
  } finally {
    if (current === generation && request === exportRequestId) button.disabled = false;
  }
}
function showCharging(status?: TariffStatus): void {
  const body = element<HTMLTableSectionElement>("charging-periods");
  body.replaceChildren();
  const events = [
    ...(status?.charging ?? []).map(interval => ({ ...interval, label: "Observed EV charging", price: "--" })),
    ...(status?.rates ?? []).filter(rate => rate.band === "EV_BONUS")
      .map(rate => ({ ...rate, label: "Estimated bonus household slot", price: `${number(rate.pence_per_kwh, 5)} p/kWh` })),
    ...(status?.unresolved ?? []).map(interval => ({ ...interval, label: "Unresolved household rate", price: "Unavailable" })),
  ].sort((a, b) => a.from.localeCompare(b.from));
  element("charging-details").hidden = !status?.adjustment_enabled;
  for (const event of events.slice(0, 200)) {
    const row = body.insertRow();
    for (const value of [
      event.label, new Date(event.from).toLocaleString(), new Date(event.to).toLocaleString(), event.price,
    ]) row.insertCell().textContent = value;
  }
  text("charging-details-note", [
    "Times are clipped to the selected window, in your browser timezone. Bonus rates cover settlement half-hours, not just charging minutes.",
    status?.ev_coverage_pct != null ? `Recorded EV coverage: ${number(status.ev_coverage_pct)}% of the relevant tariff span.` : "",
    events.length > 200 ? `Showing the first 200 of ${events.length} intervals; select a shorter range for detail.` : "",
    "Assumes Prioritise Savings with no Max/Boost charging. These are estimates, not supplier-confirmed billing slots.",
  ].filter(Boolean).join(" "));
}
function showTariff(status: TariffStatus): void {
  text("tariff-status", [
    status.tariff_name ? `${status.tariff_name} (${status.tariff_code})` : "No tariff pricing fetched.",
    status.enabled ? "Cost estimates enabled." : "Cost estimates disabled.",
    status.fetched_at ? `Fetched: ${new Date(status.fetched_at).toLocaleString()}.` : "",
    status.schedule ?? "",
    status.state === "refreshing" ? "Refreshing pricing..." : "",
    status.error_code ? `Refresh error: ${status.error_code.replaceAll("_", " ")}. Previously fetched rates are retained.` : "",
    ...status.warnings,
  ].filter(Boolean).join(" "));
  const body = element<HTMLTableSectionElement>("tariff-rates"); body.replaceChildren();
  for (const rate of status.rates) {
    const row = body.insertRow();
    for (const value of [
      rate.band.replace("ECO7_", "").toLowerCase(),
      `${number(rate.pence_per_kwh, 5)} p/kWh`,
      new Date(rate.from).toLocaleString(), new Date(rate.to).toLocaleString(),
    ]) row.insertCell().textContent = value;
  }
}
async function loadTariff(): Promise<void> {
  try { showTariff(await api<TariffStatus>("/api/tariff")); }
  catch (error) {
    text("tariff-status", error instanceof Error ? error.message : "Tariff pricing could not be loaded.");
  }
}
function duration(seconds: number): string {
  const total = Math.round(seconds * 100) / 100;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return [
    hours ? `${number(hours, 0)} h` : "",
    minutes ? `${minutes} min` : "",
    total % 60 || !total ? `${number(total % 60)} s` : "",
  ].filter(Boolean).join(" ");
}
function showError(error: unknown): void {
  if (error instanceof DOMException && error.name === "AbortError") return;
  if (error instanceof ApiError && error.status === 401 && document.getElementById("dashboard")) {
    renderLogin("Your session expired. Sign in again.");
    return;
  }
  text("message", error instanceof Error ? error.message : "Unexpected application error");
}
function clearMessage(): void { text("message", ""); }
function cleanup(): void {
  generation++;
  exportPending?.abort(); exportPending = undefined;
  recoveryRange = undefined; recoveryBusy = false; recoveryPending = false;
  recoveryHealth = undefined; recoveryConnected = false; recoveryRequestError = "";
  batteryRecovery = null; batteryRecoveryBusy = false; batteryStatusReady = false;
  batteryRequestError = ""; batteryRequestId++;
  batterySavingsRequestId++; batterySavingsFormDirty = false;
  window.clearTimeout(batteryPollTimer); batteryPollTimer = undefined;
  evRecovery = null; evRecoveryBusy = false; evStatusReady = false; evRecoveryError = "";
  evRequestId++; evConfigEpoch++;
  window.clearTimeout(evPollTimer); evPollTimer = undefined;
  window.onhashchange = null;
  stream?.close(); stream = undefined;
  chart?.destroy(); chart = undefined;
  pending?.abort(); pending = undefined;
  pendingAutomatic = false;
  dailyPage?.destroy(); dailyPage = undefined;
  dailyVisible = false; overviewInterrupted = false; overviewLoaded = false;
}
function renderLogin(message = ""): void {
  cleanup();
  root.innerHTML = `<main class="login"><div class="login-brand"><span class="brand-square" aria-hidden="true"></span><p class="eyebrow">HOME ENERGY</p>${themeSwitchMarkup()}</div><h1>Home Energy</h1>
    <p>Private electricity monitoring and inverter sizing.</p>
    <form id="login"><label>Username<input id="username" autocomplete="username" value="admin" maxlength="64" required></label>
    <label>Dashboard password<input id="password" type="password" autocomplete="current-password" required></label>
    <button type="submit">Sign in</button></form><p id="message" role="alert"></p>
    <small>${transportNotice || "Credentials stay on your Raspberry Pi. Use your trusted HTTPS address."}</small>${versionMarkup}</main>`;
  bindThemeToggle();
  text("message", message);
  element<HTMLFormElement>("login").onsubmit = async (event) => {
    event.preventDefault(); clearMessage();
    try {
      await session(element<HTMLInputElement>("password").value, element<HTMLInputElement>("username").value);
      await renderDashboard();
    } catch (error) { showError(error); }
  };
}
function deviceOptions(target: HTMLSelectElement, devices: Device[], selected: string | null): void {
  target.replaceChildren(new Option("Select electricity meter", ""));
  for (const device of devices) target.add(new Option(device.label, device.device_id));
  target.value = selected ?? "";
}
function fillPolling(): void {
  const ready = config.has_api_key && !!config.account_number && !!config.active_device_id;
  const toggle = element<HTMLButtonElement>("toggle-polling");
  toggle.textContent = config.polling_enabled ? "Stop polling" : "Start polling";
  toggle.disabled = !config.polling_enabled && !ready;
  text("polling-status", config.polling_enabled
    ? `Polling enabled. Scheduled interval: ${config.poll_interval_seconds} seconds.`
    : "Polling disabled. No new readings are being collected.");
  text("polling-help", ready
    ? "Interval: 30-3,600 seconds; default: 300. Saving an interval does not start polling."
    : "Save your API key, account number and selected meter in Settings before starting polling.");
  element<HTMLInputElement>("enabled").checked = config.polling_enabled;
  element<HTMLInputElement>("interval").value = String(config.poll_interval_seconds);
  fillRecovery();
  if (recoveryHealth && recoveryConnected && !recoveryBusy) updateRecovery(recoveryHealth);
}
async function savePolling(update: { polling_enabled?: boolean; poll_interval_seconds?: number }): Promise<void> {
  clearMessage();
  const current = generation;
  const buttons = document.querySelectorAll<HTMLButtonElement>("#toggle-polling, #settings-save");
  for (const button of buttons) button.disabled = true;
  try {
    const saved = await api<Config>("/api/config", { expected_revision: config.revision, ...update });
    if (current !== generation) return;
    replaceConfig(saved);
  } catch (error) {
    if (current === generation) showError(error);
  } finally {
    if (current === generation) {
      for (const button of buttons) button.disabled = false;
      fillPolling();
    }
  }
}
function fillSettings(): void {
  element<HTMLInputElement>("account").value = config.account_number ?? "";
  element<HTMLInputElement>("key").value = "";
  element<HTMLInputElement>("clear-key").checked = false;
  fillPolling();
  element<HTMLInputElement>("timezone").value = config.display_timezone;
  deviceOptions(element<HTMLSelectElement>("device"), config.devices, config.active_device_id);
  deviceOptions(element<HTMLSelectElement>("history-device"), config.devices, config.active_device_id);
  text("key-status", config.has_api_key ? "API key saved. Leave blank to keep it." : "No API key saved.");
  element<HTMLInputElement>("ha-url").value = config.home_assistant_url ?? "";
  element<HTMLInputElement>("ha-entity").value = config.home_assistant_entity ?? "";
  element<HTMLInputElement>("ha-token").value = "";
  element<HTMLInputElement>("ha-enabled").checked = config.home_assistant_enabled;
  element<HTMLInputElement>("tariff-enabled").checked = config.tariff_pricing_enabled;
  element<HTMLInputElement>("ev-savings-from").value = config.ev_savings_from ?? "";
  element<HTMLButtonElement>("tariff-fetch").disabled = !config.has_api_key || !config.account_number || !config.active_device_id;
  element<HTMLInputElement>("ha-clear-token").checked = false;
  text("ha-token-status", config.has_home_assistant_token ? "Token saved. Leave blank to keep it." : "No token saved.");
  element<HTMLInputElement>("foxess-serial").value = config.foxess_serial ?? "";
  element<HTMLInputElement>("foxess-key").value = "";
  element<HTMLInputElement>("foxess-enabled").checked = !!config.foxess_enabled;
  element<HTMLInputElement>("foxess-clear-key").checked = false;
  text("foxess-key-status", config.has_foxess_api_key ? "API key saved. Leave blank to keep it." : "No API key saved.");
  const evToggle = element<HTMLInputElement>("analysis-basis");
  evToggle.disabled = !config.home_assistant_url || !config.home_assistant_entity;
  if (evToggle.disabled) evToggle.checked = false;
}
function showBatteryRecovery(): void {
  element("battery-recovery-controls").hidden = !config.foxess_enabled;
  const button = element<HTMLButtonElement>("recover-battery");
  button.disabled = !config.foxess_enabled || !batteryStatusReady || batteryRecoveryBusy
    || batteryRecovery?.state === "pending";
  button.setAttribute("aria-busy", String(batteryRecoveryBusy || batteryRecovery?.state === "pending"));
  const state = batteryRecovery;
  const details = state ? [
    `Checked through ${new Date(state.cursor).toLocaleString()} of ${new Date(state.to).toLocaleString()}.`,
    `${number(state.samples_received, 0)} sample records returned; ${number(state.empty_windows, 0)} empty windows.`,
    state.expired ? "Some of the requested period fell outside raw retention." : "",
    state.worker_error ? `Storage problem: ${state.worker_error.replaceAll("_", " ")}.` : "",
  ] : [];
  let message = "";
  if (batteryRecoveryBusy) {
    message = "Requesting battery history...";
  } else if (state?.state === "pending") {
    message = state.error_code
      ? `Battery recovery is waiting after ${state.error_code.replaceAll("_", " ")}.${state.retry_at ? ` Retry after ${new Date(state.retry_at).toLocaleString()}.` : ""}`
      : "Battery recovery is queued or running; live collection continues.";
  } else if (state?.state === "paused") {
    message = `Battery recovery paused: ${(state.error_code ?? "unknown error").replaceAll("_", " ")}. Correct settings and request recovery again.`;
  } else if (state?.state === "complete") {
    message = "Battery history pass finished. Missing measurements may remain; FoxESS availability is not guaranteed.";
  }
  text("battery-recovery-status", [batteryRequestError, message, ...details].filter(Boolean).join(" "));
}

function showEVRecovery(): void {
  element("ev-recovery-controls").hidden = !config.home_assistant_enabled;
  const button = element<HTMLButtonElement>("recover-ohme");
  button.disabled = !config.home_assistant_enabled || !evStatusReady || evRecoveryBusy
    || evRecovery?.state === "pending" || !recoveryRange
    || recoveryRange.device_id !== config.active_device_id;
  button.setAttribute("aria-busy", String(evRecoveryBusy || evRecovery?.state === "pending"));
  const state = evRecovery;
  let message = "";
  if (evRecoveryBusy) message = "Requesting Ohme history...";
  else if (state?.state === "pending") message = state.error_code
    ? `Ohme recovery is waiting: ${state.error_code.replaceAll("_", " ")}.${state.retry_at ? ` Retry after ${new Date(state.retry_at).toLocaleString()}.` : ""}`
    : "Ohme recovery is queued or running; live collection continues.";
  else if (state?.state === "paused") message = `Ohme recovery paused: ${(state.error_code ?? "unknown error").replaceAll("_", " ")}. Correct settings and request recovery again.`;
  else if (state?.state === "complete") message = "Ohme history pass finished. Missing Home Assistant records remain gaps.";
  text("ev-recovery-status", [
    evRecoveryError, message,
    state ? `Checked through ${new Date(state.cursor).toLocaleString()} of ${new Date(state.to).toLocaleString()}. ${number(state.incomplete_windows, 0)} windows returned incomplete history.` : "",
    state?.expired ? "Some requested history expired from raw retention." : "",
    state?.worker_error ? `Storage problem: ${state.worker_error.replaceAll("_", " ")}.` : "",
  ].filter(Boolean).join(" "));
}

function replaceConfig(value: Config): void {
  config = value;
  evConfigEpoch++; evRequestId++;
  window.clearTimeout(evPollTimer); evPollTimer = undefined;
  evRecovery = null; evRecoveryBusy = false; evStatusReady = false; evRecoveryError = "";
  showEVRecovery();
  void refreshEVRecovery();
}

async function refreshEVRecovery(): Promise<void> {
  const current = generation, request = ++evRequestId, revision = config.revision;
  window.clearTimeout(evPollTimer); evPollTimer = undefined;
  if (!config.home_assistant_enabled) {
    evRecovery = null; evStatusReady = false; evRecoveryError = "";
    showEVRecovery();
    return;
  }
  try {
    const data = await api<{ enabled: boolean; config_revision: number; recovery: EVRecovery | null }>("/api/home-assistant/recovery");
    if (current !== generation || request !== evRequestId) return;
    if (revision !== config.revision) { await refreshEVRecovery(); return; }
    if (data.config_revision !== config.revision) {
      evStatusReady = false;
      evRecoveryError = "Settings changed in another session. Reload before using Ohme recovery.";
      showEVRecovery();
      return;
    }
    const finished = evRecovery?.state === "pending" && data.recovery?.state === "complete";
    evRecovery = data.recovery; evStatusReady = true; evRecoveryError = "";
    showEVRecovery();
    if (finished) {
      analysisDirty = true;
      if (!dailyVisible) await refresh();
    }
  } catch (error) {
    if (current !== generation || request !== evRequestId) return;
    if (error instanceof ApiError && error.status === 401) { showError(error); return; }
    evStatusReady = false;
    evRecoveryError = `Ohme recovery status unavailable: ${error instanceof Error ? error.message : "Request failed"}.`;
    showEVRecovery();
  }
  if (current === generation && request === evRequestId && (evRecovery?.state === "pending" || !evStatusReady)) {
    evPollTimer = window.setTimeout(() => { void refreshEVRecovery(); }, 5000);
  }
}

function scheduleBatteryRecovery(): void {
  window.clearTimeout(batteryPollTimer);
  batteryPollTimer = batteryRecovery?.state === "pending"
    ? window.setTimeout(() => { void refreshBatteryRecovery(); }, 5000)
    : undefined;
}

function setHeroBatteryDraw(value: number | null | undefined): void {
  text("hero-battery-value", value == null ? "--" : number(value));
  text("hero-battery-unit", value == null ? "" : "W");
}

function clearBatteryDisplay(): void {
  chart?.setBattery();
  for (const id of ["battery-soc", "battery-charge", "battery-discharge", "battery-export"]) text(id, "Unavailable");
  setHeroBatteryDraw(null);
  text("battery-history-note", "Battery samples for the selected window are unavailable.");
  element<HTMLTableSectionElement>("battery-readings").replaceChildren();
}

async function loadBatterySavings(fill = false): Promise<void> {
  const current = generation, request = ++batterySavingsRequestId;
  const clearResults = (): void => {
    for (const id of ["battery-savings-total", "battery-savings-export-energy", "battery-savings-export-value", "battery-savings-roi", "battery-savings-remaining",
      "battery-savings-countdown", "battery-savings-date"]) text(id, "Unavailable");
  };
  const savingsStatus = (message: string): void => {
    text("battery-savings-status", message);
    element("battery-savings-status").hidden = !message;
  };
  try {
    const data = await api<BatterySavings>("/api/battery/savings");
    if (current !== generation || request !== batterySavingsRequestId) return;
    if (!data.configured) {
      clearResults();
      savingsStatus("Set up battery savings in Settings.");
      text("battery-savings-results", "");
      text("battery-savings-settings-status", "Not configured.");
      return;
    }
    if (fill || !batterySavingsFormDirty) {
      element<HTMLInputElement>("battery-investment").value = String(data.investment_gbp);
      element<HTMLInputElement>("battery-opening").value = String(data.opening_gbp);
      element<HTMLInputElement>("battery-start").value = data.start_date;
      element<HTMLInputElement>("battery-include-export").checked = data.include_export;
      if (data.capacity_kwh != null) element<HTMLInputElement>("battery-capacity").value = String(data.capacity_kwh);
      if (data.efficiency_pct != null) element<HTMLInputElement>("battery-efficiency").value = String(data.efficiency_pct);
      batterySavingsFormDirty = false;
    }
    text("battery-savings-settings-status", `Tracking starts ${new Date(data.from).toLocaleString()}. Opening savings must be from before this time.`);
    if ("warning" in data) {
      clearResults();
      savingsStatus(data.warning);
      text("battery-savings-results", "");
      return;
    }
    text("battery-savings-total", money(data.total_savings_gbp));
    text("battery-savings-export-energy", data.export_kwh == null ? "Unavailable" : `${number(data.export_kwh, 3)} kWh`);
    text("battery-savings-export-value", money(data.export_value_gbp));
    text("battery-savings-roi", data.roi_pct == null ? "Unavailable" : `${number(data.roi_pct, 1)}%`);
    text("battery-savings-remaining", money(data.remaining_gbp));
    text("battery-savings-countdown", data.payback_days == null ? "Unavailable"
      : data.payback_days === 0 ? "Estimated payback reached"
      : `${number(Math.ceil(data.payback_days), 0)} days`);
    text("battery-savings-date", data.breakeven_at ? new Date(data.breakeven_at).toLocaleDateString()
      : data.payback_days === 0 ? "Not recorded" : "Unavailable");
    const status = !data.available ? "No intervals with tariff, EV and export evidence are available yet. Check FoxESS, tariff pricing and EV history."
      : !data.include_export ? "Export is excluded from savings and ROI. Enable it in Battery savings settings if all export comes from the battery."
      : data.export_incomplete ? "Export or charging-cost evidence is incomplete; savings and ROI are estimates." : "";
    savingsStatus([status, data.export_error ? `Export collection: ${data.export_error}.` : ""].filter(Boolean).join(" "));
    text("battery-savings-results", [
        `Since ${new Date(data.from).toLocaleString()}: peak household import avoided ${money(data.avoided_cost_gbp)}, less allocated charging ${money(data.charge_cost_gbp)}.`,
        `Supplier export: ${data.export_available_slots} of ${data.export_expected_slots} completed half-hours recorded; ${data.export_priced_slots} priced. Known export charging cost ${money(data.export_charge_cost_gbp)}.`,
        data.export_last_success ? `Last export collection ${new Date(data.export_last_success).toLocaleString()}.` : "Export collection has not succeeded yet.",
        `Battery sample coverage ${number(data.coverage_pct, 1)}%; tariff, EV and export evidence covers ${number(data.price_coverage_pct, 1)}% of sampled time.`,
        data.attribution_incomplete ? "Some energy or periods could not be attributed; savings are incomplete." : "Missing periods are not included.",
        data.forecast_note,
      ].filter(Boolean).join(" "));
  } catch (error) {
    if (current !== generation || request !== batterySavingsRequestId) return;
    clearResults();
    savingsStatus(`Savings unavailable: ${error instanceof Error ? error.message : "Request failed"}.`);
    text("battery-savings-results", "");
    text("battery-savings-settings-status", "Savings settings could not be loaded.");
  }
}

function batteryConfigMatches(revision: number): boolean {
  if (revision === config.revision) return true;
  batteryRecovery = null; batteryStatusReady = false;
  batteryRequestError = "Settings changed in another session. Reload the page before using battery history.";
  text("battery-health", batteryRequestError);
  clearBatteryDisplay();
  showBatteryRecovery();
  return false;
}

async function refreshBatteryRecovery(): Promise<void> {
  const current = generation, request = ++batteryRequestId, revision = config.revision;
  try {
    const data = await api<{ enabled: boolean; config_revision: number; recovery: BatteryRecovery | null }>("/api/battery/recovery");
    if (current !== generation || request !== batteryRequestId) return;
    if (revision !== config.revision) { await loadBattery(); return; }
    if (!batteryConfigMatches(data.config_revision)) return;
    const finished = batteryRecovery?.state === "pending" && data.recovery?.state === "complete";
    batteryRecovery = data.recovery; batteryStatusReady = true; batteryRequestError = "";
    void loadBatterySavings();
    showBatteryRecovery();
    if (finished) { await loadBattery(); return; }
  } catch (error) {
    if (current !== generation || request !== batteryRequestId) return;
    if (error instanceof ApiError && error.status === 401) { showError(error); return; }
    batteryStatusReady = false;
    batteryRequestError = `Battery recovery status unavailable: ${error instanceof Error ? error.message : "Request failed"}.`;
    showBatteryRecovery();
  }
  scheduleBatteryRecovery();
}

async function loadBattery(): Promise<void> {
  const current = generation, request = ++batteryRequestId, revision = config.revision;
  window.clearTimeout(batteryPollTimer); batteryPollTimer = undefined;
  const section = element("battery-status");
  section.hidden = !config.foxess_enabled;
  if (!config.foxess_enabled) {
    chart?.setBattery();
    batteryRecovery = null; batteryStatusReady = false; batteryRequestError = "";
    setHeroBatteryDraw(null);
    showBatteryRecovery();
    return;
  }
  try {
    const query = new URLSearchParams({ from: viewRange.from.toISOString(), to: viewRange.to.toISOString() });
    const data = await api<BatteryData>(`/api/battery?${query}`);
    if (current !== generation || request !== batteryRequestId) return;
    if (revision !== config.revision) { await loadBattery(); return; }
    if (!batteryConfigMatches(data.config_revision)) return;
    void loadBatterySavings();
    batteryRecovery = data.recovery; batteryStatusReady = true; batteryRequestError = "";
    chart?.setBattery(data.enabled ? data : undefined);
    showBatteryRecovery();
    const latest = data.latest;
    text("battery-health", `FoxESS: ${data.health.state}${data.health.error_code ? ` (${data.health.error_code})` : ""}. Latest sample: ${latest ? new Date(latest.read_at).toLocaleString() : "unavailable"}.`);
    const format = (value: number | null | undefined, unit: string): string => value == null ? "Unavailable" : `${number(value)} ${unit}`;
    text("battery-soc", format(latest?.soc_pct, "%"));
    text("battery-charge", format(latest?.charge_w, "W"));
    text("battery-discharge", format(latest?.discharge_w, "W"));
    text("battery-export", format(latest?.export_w, "W"));
    setHeroBatteryDraw(latest?.discharge_w);
    text("battery-history-note", [
      `${number(data.readings.length, 0)} ${data.readings.length === 1 ? "sample" : "samples"} in the selected window: ${new Date(data.from).toLocaleString()} to ${new Date(data.to).toLocaleString()}.`,
      data.truncated ? "Only the newest 5,000 samples are shown; select a shorter window." : "",
      Date.parse(data.from) < Date.parse(data.retained_from) ? `Raw battery retention begins ${new Date(data.retained_from).toLocaleString()}.` : "",
      "Measurements may be delayed or missing; inverter export is not settled export.",
    ].filter(Boolean).join(" "));
    const body = element<HTMLTableSectionElement>("battery-readings");
    body.replaceChildren();
    for (const reading of [...data.readings].reverse()) {
      const row = body.insertRow();
      for (const value of [
        new Date(reading.read_at).toLocaleString(), format(reading.soc_pct, "%"),
        format(reading.charge_w, "W"), format(reading.discharge_w, "W"),
        format(reading.export_w, "W"), format(reading.import_w, "W"),
      ]) row.insertCell().textContent = value;
    }
  } catch (error) {
    if (current !== generation || request !== batteryRequestId) return;
    if (error instanceof ApiError && error.status === 401) { showError(error); return; }
    batteryStatusReady = false;
    text("battery-health", error instanceof Error ? error.message : "Battery data could not be loaded.");
    clearBatteryDisplay();
    batteryRequestError = `Battery data unavailable: ${error instanceof Error ? error.message : "Request failed"}.`;
    showBatteryRecovery();
  }
  scheduleBatteryRecovery();
}
function draft(): Record<string, unknown> {
  const data: Record<string, unknown> = {
    account_number: element<HTMLInputElement>("account").value.trim(),
    active_device_id: element<HTMLSelectElement>("device").value || null,
  };
  const key = element<HTMLInputElement>("key").value;
  if (key) data.api_key = key;
  return data;
}
function localDate(date: Date): string {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}
function setWindow(from: Date, to: Date): void {
  viewRange = { from, to };
  element<HTMLInputElement>("from").value = localDate(from);
  element<HTMLInputElement>("to").value = localDate(to);
  element<HTMLButtonElement>("next-window").disabled =
    to.getTime() + (to.getTime() - from.getTime()) > Date.now();
  text("window-mode", followLatest ? "Latest window" : "Fixed window");
  void loadBattery();
  void refreshEVRecovery();
}
function setRange(minutes: number): void {
  selectedMinutes = minutes;
  followLatest = true;
  for (const button of document.querySelectorAll<HTMLButtonElement>("[data-minutes]")) {
    button.setAttribute("aria-pressed", String(Number(button.dataset.minutes) === minutes));
  }
  const end = new Date();
  setWindow(new Date(end.getTime() - minutes * 60000), end);
}
function setCustomWindow(from: Date, to: Date): void {
  selectedMinutes = 0; followLatest = false;
  setWindow(from, to);
  for (const button of document.querySelectorAll<HTMLButtonElement>("[data-minutes]")) button.setAttribute("aria-pressed", "false");
  clearMessage(); void refresh();
}
function shiftWindow(direction: number): void {
  const span = viewRange.to.getTime() - viewRange.from.getTime();
  const to = new Date(viewRange.to.getTime() + direction * span);
  const from = new Date(viewRange.from.getTime() + direction * span);
  if (span <= 0 || from.getTime() < 0 || to.getTime() > Date.now()) return;
  followLatest = false;
  setWindow(from, to);
  clearMessage(); void refresh();
}
function fillAutoRefresh(): void {
  element<HTMLInputElement>("graph-auto-refresh").checked = autoRefresh;
  text("graph-refresh-status", autoRefresh
    ? "Graph auto-refresh is on. Dragging or window arrows keep selected dates fixed; presets return to the latest window."
    : "Graph auto-refresh is off. Live readings and meter polling continue unchanged; use Refresh graph to update this view.");
}
async function refresh(automatic = false, attempt = 0): Promise<void> {
  if (dailyVisible) return;
  if (automatic && pending && attempt === 0) return;
  exportPending?.abort(); exportPending = undefined;
  analysisDirty = false;
  recoveryRange = undefined; fillRecovery();
  if (!automatic) {
    for (const id of ["coverage", "energy", "peak", "above-6kw-time", "above-6kw-energy", "above-6kw-excess", "above-6kw-load-cost", "above-6kw-excess-cost"]) text(id, "--");
    text("pricing-note", "");
    element("thresholds").replaceChildren(); element("days").replaceChildren(); chart?.clear();
    showCharging(); text("off-peak-status", "");
  } else chart?.setExport();
  const selected = element<HTMLSelectElement>("history-device").value;
  if (!selected) { text("analysis-status", "Configure a meter to begin collecting history."); return; }
  pending?.abort();
  const controller = new AbortController();
  pending = controller;
  pendingAutomatic = automatic;
  const current = generation;
  try {
    const { from: start, to: end } = viewRange;
    const query = new URLSearchParams({ from: start.toISOString(), to: end.toISOString(), device_id: selected });
    const excludeEV = element<HTMLInputElement>("analysis-basis").checked;
    if (excludeEV) query.set("exclude_ev", "true");
    text("energy-label", excludeEV ? "Estimated non-EV import" : "Estimated import");
    text("peak-label", excludeEV ? "Derived non-EV peak" : "Sampled peak");
    text("peak-hint", excludeEV ? "Supported readings outside charging transitions" : "Highest observed reading");
    text("coverage-hint", excludeEV ? "Joint meter / Ohme, minus transition gaps" : "Within the selected window");
    text("above-6kw-hint", excludeEV ? "Scheduled peak hours, excluding EV" : "Scheduled peak hours only");
    text("inverter-window", excludeEV ? "EXCLUDING EV / SELECTED WINDOW" : "SELECTED WINDOW");
    text("days-label", excludeEV ? "Daily derived non-EV peaks" : "Daily sampled peaks");
    text("analysis-basis-note", excludeEV
      ? "EV power is subtracted before calculating these estimates. The minute before and after recorded charging starts/stops is unknown, reducing coverage rather than guessing household demand. Missing Ohme data is also unknown, not zero. Live demand remains whole-meter grid import. EV exclusion requires retained raw history."
      : "Analytics include all grid import, including EV charging. Turn on Exclude EV charging after configuring Home Assistant.");
    text("analysis-status", "Calculating observed demand...");
    const storage = await api<StorageStatus>(`/api/storage?device_id=${encodeURIComponent(selected)}`, undefined, controller.signal);
    const archived = storage.retention && start.getTime() * 1000 < storage.retention.five_before_us;
    const timezone = archived ? storage.retention?.archive_timezone ?? config.display_timezone : config.display_timezone;
    const summary = await api<Summary>(`/api/analytics/summary?${query}&timezone=${encodeURIComponent(timezone)}`, undefined, controller.signal);
    const history = await api<History>(`/api/analytics/history?${query}&interval=auto&max_points=${archived ? 4000 : 1500}`, undefined, controller.signal);
    let peaks: DailyPeaks | undefined;
    let peakError = "";
    try {
      peaks = await api<DailyPeaks>(`/api/analytics/daily-peaks?${query}&timezone=${encodeURIComponent(timezone)}`, undefined, controller.signal);
    } catch (error) {
      if (controller.signal.aborted || error instanceof ApiError && error.status === 401) throw error;
      peakError = error instanceof Error ? error.message : "Daily peaks could not be loaded.";
    }
    let rates: TariffStatus["rates"] = [];
    let tariff: TariffStatus | undefined;
    let tariffNote = "";
    try {
      tariff = await api<TariffStatus>(`/api/tariff?${query}`, undefined, controller.signal);
      rates = tariff.rates;
      tariffNote = tariff.adjustment_enabled
        ? [
          "Shading distinguishes scheduled off-peak and estimated EV bonus half-hours. Unresolved slots are not assumed to be peak-priced.",
          ...tariff.warnings,
        ].join(" ")
        : rates.length
        ? "Off-peak shading uses cached household night-rate intervals only; missing tariff periods are not inferred."
        : "No cached household tariff intervals cover this meter/window. Fetch pricing in Settings to identify off-peak slots.";
    } catch (error) {
      if (controller.signal.aborted || error instanceof ApiError && error.status === 401) throw error;
      tariffNote = `Off-peak indicators unavailable: ${error instanceof Error ? error.message : "Tariff request failed."}`;
    }
    if (current !== generation || controller.signal.aborted) return;
    const revision = summary.pricing.pricing_revision;
    if (tariff && (tariff.adjustment_enabled || revision) && (
      summary.data_version !== history.data_version
      || revision && (tariff.pricing_revision !== revision
        || peaks?.daily_peaks.some(day => day.pricing.pricing_revision && day.pricing.pricing_revision !== revision))
    )) {
      if (attempt < 2) { await refresh(automatic, attempt + 1); return; }
      throw new Error("Charging evidence changed during analysis. Refresh to load consistent costs and tariff shading.");
    }
    if (start.getTime() >= Math.max(
      Date.now() - Math.min(storage.policy.raw_days, 31) * 86400000 - 60000,
      (storage.retention?.raw_before_us ?? 0) / 1000,
    ) && start.getTime() < Date.now() - 180000) {
      recoveryRange = { from: start.toISOString(), to: end.toISOString(), device_id: selected };
    }
    fillRecovery();
    const above6kw = summary.peak_thresholds.find(value => value.threshold_w === 6000);
    if (!above6kw) throw new Error("Analysis is missing the 6 kW threshold.");
    text("coverage", `${number(summary.coverage_pct)}%`);
    text("energy", `${number(summary.import_energy_kwh)} kWh`);
    text("peak", summary.sampled_peak_w === null ? "Unavailable" : `${number(summary.sampled_peak_w / 1000)} kW`);
    text("above-6kw-time", above6kw.seconds_above !== null ? duration(above6kw.seconds_above) : "Unavailable");
    text("above-6kw-energy", above6kw.energy_when_above_kwh === null ? "Unavailable" : `${number(above6kw.energy_when_above_kwh, 3)} kWh`);
    text("above-6kw-excess", above6kw.excess_energy_kwh === null ? "Unavailable" : `${number(above6kw.excess_energy_kwh, 3)} kWh`);
    const loadCost = summary.peak_pricing.enabled ? money(summary.peak_pricing.energy_when_above_gbp) : "Pricing disabled";
    const excessCost = summary.peak_pricing.enabled ? money(summary.peak_pricing.excess_energy_gbp) : "Pricing disabled";
    text("above-6kw-load-cost", loadCost);
    text("above-6kw-excess-cost", excessCost);
    text("pricing-note", [
      summary.peak_pricing.warning,
      summary.peak_pricing.price_coverage_pct !== null ? `Applicable prices cover ${number(summary.peak_pricing.price_coverage_pct)}% of observed peak time above 6 kW.` : "",
      "Costs cover observed energy only, not missing telemetry. Exceeding 6 kW does not itself incur an extra Octopus charge.",
    ].filter(Boolean).join(" "));
    text("analysis-status", `${number(summary.observed_seconds / 3600)} observed hours of ${number(summary.requested_seconds / 3600)}. Chart buckets: ${history.interval_seconds / 60} min. Calendar days: ${timezone}. Range: ${new Date(summary.from).toLocaleString()} - ${new Date(summary.to).toLocaleString()}. Retention: raw ${storage.policy.raw_days} days, five-minute ${storage.policy.five_minute_days} days, daily ${storage.policy.daily_days} days. ${[...new Set([...summary.warnings, ...history.warnings])].join(". ")}`);
    const thresholdBody = element<HTMLTableSectionElement>("thresholds");
    thresholdBody.replaceChildren();
    const row = thresholdBody.insertRow();
    for (const cell of [
      `${above6kw.threshold_w / 1000} kW`, above6kw.time_above_pct === null ? "Unavailable" : `${number(above6kw.time_above_pct)}%`,
      above6kw.energy_when_above_kwh === null ? "Unavailable" : `${number(above6kw.energy_when_above_kwh, 3)} kWh`,
      above6kw.excess_energy_kwh === null ? "Unavailable" : `${number(above6kw.excess_energy_kwh, 3)} kWh`,
      loadCost, excessCost,
    ]) row.insertCell().textContent = cell;
    const days = element<HTMLTableSectionElement>("days"); days.replaceChildren();
    text("days-status", peaks
      ? `Five calendar days ending at the viewed window, newest first. Calendar timezone: ${peaks.timezone}. The final day may be partial. Costs cover observed peak-hour energy only; excess cost prices only the portion above 6 kW. ${[...new Set([...peaks.warnings, ...peaks.daily_peaks.map(day => day.peak_pricing.warning)])].join(" ")}`
      : `Daily peaks unavailable: ${peakError}`);
    for (const day of [...peaks?.daily_peaks ?? []].reverse()) {
      const row = days.insertRow();
      const link = document.createElement("a");
      link.href = dayLink(day.date, selected, peaks!.timezone, excludeEV);
      link.textContent = day.date;
      link.className = "day-date-link";
      link.setAttribute("aria-label", `View analysis for ${day.date}`);
      link.onclick = () => { overviewScroll = window.scrollY; };
      row.insertCell().append(link);
      for (const value of [
        day.sampled_peak_w === null ? "Unavailable" : `${number(day.sampled_peak_w / 1000)} kW`,
        `${number(day.coverage_pct)}%`,
      ]) row.insertCell().textContent = value;
      const cell = row.insertCell();
      cell.textContent = day.peak_pricing.enabled ? money(day.peak_pricing.excess_energy_gbp) : "Pricing disabled";
      cell.title = [
        day.peak_pricing.warning,
        day.peak_pricing.price_coverage_pct !== null ? `Applicable prices cover ${number(day.peak_pricing.price_coverage_pct)}% of observed peak time above 6 kW.` : "",
      ].filter(Boolean).join(" ");
    }
    text("off-peak-status", tariffNote);
    text("ev-chart-status", history.series.mean_ev_w.some((value, i) =>
      value !== null && value !== 0 && history.series.ev_coverage_pct[i] === 100)
      ? "EV charging shows recorded Home Assistant mean power in both analysis views. Zero power is hidden; incomplete EV buckets are gaps, not zero."
      : history.series.mean_ev_w.some(value => value !== null)
        ? "No non-zero EV power is available in fully covered buckets for this window. Zero power is hidden; incomplete EV buckets are gaps."
        : "EV charging line unavailable for this meter/window. Configure Home Assistant for the active meter and select retained EV history.");
    showCharging(tariff);
    chart?.update(history, rates, tariff?.charging, tariff?.unresolved);
    void loadGraphExport(history, selected);
    overviewLoaded = true;
    lastRefresh = Date.now();
  } catch (error) {
    if (!controller.signal.aborted && current === generation) {
      text("analysis-status", "Analysis could not be loaded.");
      showError(error);
    }
  } finally {
    if (pending === controller) { pending = undefined; pendingAutomatic = false; }
  }
}
async function loadGraphExport(history: History, device: string): Promise<void> {
      const current = generation, revision = config.revision;
      if (device !== config.active_device_id) {
        text("export-chart-status", "Export history is available only for the active meter.");
        return;
      }
      if (Date.parse(history.to) - Date.parse(history.from) > 31 * 86400000) {
        text("export-chart-status", "Export history is available for windows up to 31 days.");
        return;
      }
      const controller = new AbortController();
      exportPending = controller;
      text("export-chart-status", "Loading supplier export readings...");
      try {
        const query = new URLSearchParams({ from: history.from, to: history.to, device_id: device });
        const data = await api<ExportHistory>(`/api/export/history?${query}`, undefined, controller.signal);
        if (controller.signal.aborted || current !== generation || revision !== config.revision) return;
        chart?.setExport(data);
        text("export-chart-status", data.slots.length
          ? "Grid export is supplier-reported energy per half-hour, on a separate kWh scale. Missing slots are gaps; readings may be delayed."
          : "No supplier export readings are available for this window.");
      } catch (error) {
        if (controller.signal.aborted || current !== generation) return;
        text("export-chart-status", `Export history unavailable: ${error instanceof Error ? error.message : "Request failed"}`);
        if (error instanceof ApiError && error.status === 401) showError(error);
      } finally {
        if (exportPending === controller) exportPending = undefined;
      }
}
function connect(): void {
  stream?.close();
  stream = new EventSource("/api/telemetry/live");
  stream.onopen = () => {
    dailyPage?.connection(true);
    recoveryConnected = true;
    text("stream-health", "Dashboard connected");
  };
  stream.onerror = async () => {
    dailyPage?.connection(false);
    recoveryConnected = false;
    renderCharger();
    text("stream-health", "Reconnecting to dashboard...");
    if (recoveryPending || recoveryBusy) showRecovery("disconnected",
      "Live status updates are disconnected, so recovery progress is unknown. The server may still be working; this does not mean recovery has finished. Reconnecting...");
    try { await session(); } catch (error) { showError(error); }
  };
  stream.addEventListener("snapshot", (event: MessageEvent<string>) => {
    try {
      const snapshot: Snapshot = JSON.parse(event.data);
      dailyPage?.update(snapshot);
      const measuredDemand = snapshot.reading?.demand_w ?? null;
      const demand = measuredDemand !== null && Math.abs(measuredDemand) <= NET_DEMAND_DEADBAND_W
        ? 0
        : measuredDemand;
      text("demand", demand === null ? "--" : number(Math.abs(demand) >= 1000 ? demand / 1000 : demand));
      text("demand-unit", demand !== null && Math.abs(demand) >= 1000 ? "kW" : "W");
      const measured = snapshot.reading ? new Date(snapshot.reading.read_at).toLocaleString() : "No reading yet";
      text("read-at", `Last measurement: ${measured}`);
      const loadPct = demand === null ? null : Math.max(0, demand) / 60;
      text("hero-load-pct", demand === null ? "--" : demand < 0 ? `${number(Math.abs(demand) / 60, 1)}% export` : `${number(loadPct!, 1)}% of Ref`);
      text("hero-headroom", demand === null ? "--" : demand <= 6000
        ? `${number((6000 - Math.max(0, demand)) / 1000)} kW`
        : `0 kW (+${number((demand - 6000) / 1000)} kW)`);
      text("hero-direction", demand === null ? "--" : demand < 0 ? "Export" : "Import");
      const fill = element("capacity-fill");
      fill.style.width = demand === null ? "0%" : `${Math.min(100, Math.max(0, demand) / 60)}%`;
      fill.dataset.over = String(demand !== null && demand > 6000);
      const h = snapshot.health;
      recoveryConnected = true;
      const recoveryFinished = recoveryPending && h.recovery_state === "complete"
        && snapshot.device_id === config.active_device_id;
      recoveryPending = h.recovery_pending;
      recoveryHealth = h;
      if (!recoveryBusy) updateRecovery(h);
      const ev = snapshot.home_assistant;
      renderCharger(ev);
      text("home-assistant-health", ev
        ? [
          `Ohme via Home Assistant: ${ev.state.replaceAll("_", " ")}`,
          ev.power_w !== null ? `${number(ev.power_w / 1000)} kW` : "",
          ev.reported_at ? `Reported: ${new Date(ev.reported_at).toLocaleTimeString()}` : "",
          ev.error_code === "home_assistant_freshness_access_denied"
            ? "Freshness check denied; verify the Home Assistant token and administrator access, then save settings."
            : ev.error_code?.replaceAll("_", " ") ?? "",
          ev.recovery_cursor_at ? `Recovering history from ${new Date(ev.recovery_cursor_at).toLocaleString()}` : "",
        ].filter(Boolean).join(" | ")
        : "Ohme via Home Assistant: disabled");
      text("collector-health", `${h.polling_state.replaceAll("_", " ")} / ${h.telemetry_state} / storage ${h.storage_state}`);
      element("collector-health").className = h.telemetry_state === "fresh" && h.polling_state === "running" && h.storage_state === "ok" ? "healthy" : "warning";
      text("upstream-health", [
        h.last_success_at ? `API contact: ${new Date(h.last_success_at).toLocaleTimeString()}` : "No successful API contact",
        h.last_attempt_at ? `Last attempt: ${new Date(h.last_attempt_at).toLocaleTimeString()}` : "",
        h.last_stored_at ? `Last write: ${new Date(h.last_stored_at).toLocaleTimeString()}` : "",
        h.error_code ?? "", h.next_attempt_at ? `Next attempt: ${new Date(h.next_attempt_at).toLocaleTimeString()}` : "",
        h.recovery_pending ? `Recovering history: ${h.recovery_cursor_at ?? "pending"} to ${h.recovery_target_at ?? "pending"}; live collection continues.` : "",
        h.recovery_error ? `Historical recovery paused: ${h.recovery_error}. Live collection continues; save settings or test saved connectivity to retry.` : "",
        h.recovery_gap_count ? `${h.recovery_gap_count} historical windows have missing or unavailable samples.` : "",
        h.storage_paused ? "Collection paused: storage limit or free-space reserve reached." : "",
        h.database_bytes != null ? `Storage: ${number(h.database_bytes / 1048576)} / ${number(h.storage_budget_bytes / 1048576)} MiB` : "",
        h.disk_free_bytes != null ? `Disk free: ${number(h.disk_free_bytes / 1048576)} MiB` : "",
        h.low_disk ? "Low disk space. Free space or extend storage." : "",
        h.maintenance_error ? `Maintenance error: ${h.maintenance_error}` : "",
        h.last_maintenance_at ? `Maintenance: ${new Date(h.last_maintenance_at).toLocaleString()}` : "",
      ].filter(Boolean).join(" | "));
      if (snapshot.device_id !== config.active_device_id) {
        const current = generation, revision = config.revision;
        void api<Config>("/api/config").then(value => {
          if (current !== generation || revision !== config.revision) return;
          replaceConfig(value);
          if (autoRefresh) { fillSettings(); return refresh(); }
          text("graph-refresh-status", "The active meter changed. Graph remains paused; refresh to load the updated settings.");
        }).catch(showError);
      }
      const versionChanged = snapshot.data_version !== lastVersion;
      lastVersion = snapshot.data_version;
      analysisDirty ||= versionChanged || recoveryFinished;
      if (!dailyVisible && autoRefresh && !pending && (recoveryFinished || (analysisDirty && Date.now() - lastRefresh > 60000)) && !document.hidden) {
        if (followLatest && selectedMinutes) setRange(selectedMinutes);
        void refresh(true);
      }
    } catch (error) { showError(error); }
  });
}
const evWindowFormat = new Intl.DateTimeFormat(undefined, {
  weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short",
});
function renderCharger(ev?: Snapshot["home_assistant"]): void {
  element("ev-status").hidden = !config.home_assistant_enabled;
  const now = Date.now();
  const fresh = (at?: string | null) => !!at && now - Date.parse(at) <= 120_000;
  const charger = fresh(ev?.charger?.checked_at) ? ev?.charger : null;
  const status = charger?.status;
  const power = fresh(ev?.reported_at) ? ev?.power_w : null;
  const charging = status ? status === "charging" : power != null ? power > 0 : null;
  const charge = element("ev-charging");
  charge.className = charging ? "healthy" : "";
  const chargeLabel = charging === null ? "Charging status unknown" : charging
    ? `Charging${power != null && power > 0 ? ` · ${number(power / 1000)} kW` : ""}`
    : status === "paused" ? "Charging paused" : status === "finished" ? "Charging finished"
    : status === "pending_approval" ? "Awaiting approval" : "Not charging";
  if (charge.textContent !== chargeLabel) charge.textContent = chargeLabel;
  const plugLabel = status === "unplugged" ? "Unplugged" : status ? "Plugged in" : "Plug status unknown";
  if (element("ev-plug").textContent !== plugLabel) text("ev-plug", plugLabel);

  const windows = charger?.windows?.filter(window => Date.parse(window.end) > now);
  const note = status === "unplugged" ? "No active charging plan."
    : windows == null ? ev?.charger?.error_code === "home_assistant_access_denied"
      ? "Charging plan unavailable. Check Home Assistant token permissions, then save settings."
      : "Charging plan unavailable."
    : windows.length ? "Current and upcoming Ohme plan · browser local time"
      : "Ohme has not reported any upcoming charging windows.";
  if (element("ev-plan-note").textContent !== note) text("ev-plan-note", note);
  const list = element("ev-windows");
  const labels = (windows ?? []).map(({ start, end }) => `${evWindowFormat.format(new Date(start))} – ${evWindowFormat.format(new Date(end))}`);
  if (labels.length !== list.children.length || labels.some((label, index) => list.children[index]?.textContent !== label)) {
    list.replaceChildren(...labels.map(label => {
      const item = document.createElement("li");
      item.textContent = label;
      return item;
    }));
  }
}
type DiagnosticEvent = { id: number; at: string; level: string; source: string; message: string };
let diagnosticBefore: number | undefined;
async function loadDiagnostics(older = false): Promise<void> {
  const status = element("diagnostics-status");
  status.textContent = "Loading collection history...";
  try {
    const query = older && diagnosticBefore ? `?before=${diagnosticBefore}` : "";
    const result = await api<{ events: DiagnosticEvent[]; dropped: number }>(`/api/diagnostics${query}`);
    const body = element<HTMLTableSectionElement>("diagnostics-events");
    if (!older) body.replaceChildren();
    for (const event of result.events) {
      const row = body.insertRow();
      for (const value of [new Date(event.at).toLocaleString(), event.level, event.source, event.message]) {
        row.insertCell().textContent = value;
      }
    }
    diagnosticBefore = result.events.at(-1)?.id;
    element<HTMLButtonElement>("diagnostics-older").disabled = result.events.length < 100;
    status.textContent = [
      body.rows.length ? `Showing ${body.rows.length} events, newest first.` : "No recorded events yet.",
      result.dropped ? `${result.dropped} events could not be recorded since startup; check container logs and storage.` : "",
    ].filter(Boolean).join(" ");
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Collection history could not be loaded.";
  }
}
function route(): void {
  const settings = location.hash === "#settings";
  const diagnostics = location.hash === "#diagnostics";
  const wasDaily = dailyVisible;
  dailyVisible = location.hash.startsWith("#day/");
  element("overview").hidden = settings || diagnostics || dailyVisible;
  element("settings-page").hidden = !settings;
  element("daily-page").hidden = !dailyVisible;
  element("diagnostics-page").hidden = !diagnostics;
  if (diagnostics) void loadDiagnostics();
  if (dailyVisible) {
    if (!wasDaily) { overviewInterrupted = !!pending || !overviewLoaded; pending?.abort(); }
    clearMessage();
    void dailyPage?.open(location.hash, !wasDaily).catch(showError);
    window.scrollTo(0, 0);
  } else {
    dailyPage?.hide();
    if (wasDaily && !settings && !diagnostics) {
      requestAnimationFrame(() => { window.scrollTo(0, overviewScroll); });
    }
    if (!settings && !diagnostics && overviewInterrupted) { overviewInterrupted = false; void refresh(); }
  }
  for (const link of document.querySelectorAll<HTMLAnchorElement>(".top-nav a")) {
    const active = settings ? link.hash === "#settings"
      : diagnostics ? link.hash === "#diagnostics"
      : dailyVisible ? link.hash === "#inverters"
      : link.hash === (location.hash === "#history" || location.hash === "#inverters" ? location.hash : "#overview");
    link.classList.toggle("is-active", active);
    if ((settings && link.hash === "#settings") || (diagnostics && link.hash === "#diagnostics")) link.setAttribute("aria-current", "true");
    else link.removeAttribute("aria-current");
  }
  if (settings || diagnostics) window.scrollTo(0, 0);
  else if (!dailyVisible && !wasDaily && location.hash.length > 1) document.getElementById(location.hash.slice(1))?.scrollIntoView();
}
async function renderDashboard(): Promise<void> {
  cleanup();
  config = await api<Config>("/api/config");
  lastVersion = -1;
  root.innerHTML = `<div id="dashboard" class="sheet"><a class="skip-link" href="#overview">Skip to dashboard</a>
    <div class="frame"><header class="masthead"><div class="brand-zone">
    <a class="brand-mark" href="#overview" aria-label="Home Energy overview"><span class="brand-square" aria-hidden="true"></span><span class="brand-title">Home Energy</span></a>
    <span class="local-badge">LOCAL / RASPBERRY PI</span>${themeSwitchMarkup()}</div>
    <nav class="top-nav" aria-label="Dashboard navigation">
    <a class="nav-btn is-active" href="#overview">Overview</a>
    <a class="nav-btn" href="#history">Demand history</a>
    <a class="nav-btn" href="#inverters">Inverter sizing</a>
    <a class="nav-btn" href="#diagnostics">Collection history</a>
    <a class="nav-btn" href="#settings">Settings</a>
    ${authenticationRequired ? '<button id="logout" class="nav-btn nav-logout" type="button">Sign out</button>' : ""}
    </nav></header><div class="workspace"><p id="message" role="alert"></p><main id="overview">
    <h1 class="sr-only">Home Energy</h1>
    ${authenticationRequired ? "" : '<p class="access-warning" role="note">Login disabled: anyone who can reach this dashboard can view data and change settings. Trusted LAN only.</p>'}
    <div class="upper-band">
    <section class="demand-panel live-card" aria-label="Live demand and key metrics">
      <div class="section-kicker"><span><strong>01 / Live Net Demand</strong></span><span id="read-at">No reading yet</span></div>
      <div class="hero-readout">
        <div class="hero-metric"><span class="hero-label">Net Demand</span><div class="hero-number-group"><strong id="demand" class="hero-value">--</strong> <span id="demand-unit" class="hero-unit">W</span></div></div>
        <div class="hero-metric"><span class="hero-label">Grid Direction</span><strong id="hero-direction" class="hero-value">--</strong></div>
        <div class="hero-metric"><span class="hero-label">Battery Draw</span><strong id="hero-battery-draw" class="hero-value"><span id="hero-battery-value">--</span> <span id="hero-battery-unit" class="hero-unit"></span></strong></div>
      </div>
      <div class="capacity-block">
        <div class="capacity-bar-meta"><span>0.00 kW</span><span>3.00 kW Midpoint</span><span>6.00 kW Reference</span></div>
        <div class="capacity-track"><div id="capacity-fill" class="capacity-fill"></div><div class="capacity-tick-mid"></div></div>
        <div class="capacity-specs">
          <span>Current Load <strong id="hero-load-pct" class="accent">--</strong></span>
          <span>Available Headroom <strong id="hero-headroom">--</strong></span>
          <span>Reference Limit <strong>6.00 kW</strong></span>
        </div>
      </div>
      <div class="kpi-strip metrics" aria-label="Energy overview">
        <article><span class="channel">CH.02</span><p id="energy-label">Estimated import</p><strong id="energy">--</strong><small>Within the selected window</small></article>
        <article><span class="channel">CH.03</span><p id="peak-label">Sampled peak</p><strong id="peak">--</strong><small id="peak-hint">Highest observed reading</small></article>
        <article><span class="channel">CH.04</span><p>Observed coverage</p><strong id="coverage">--</strong><small id="coverage-hint">Within the selected window</small></article>
        <article class="threshold-card"><span class="channel">CH.05</span><p>Peak time above 6 kW</p><strong id="above-6kw-time">--</strong>
        <small>Energy while above: <span id="above-6kw-energy">--</span><br>Excess beyond 6 kW: <span id="above-6kw-excess">--</span><br>Cost while above: <span id="above-6kw-load-cost">--</span><br>Cost of excess: <span id="above-6kw-excess-cost">--</span><br><span id="above-6kw-hint">Observed within the selected window</span></small></article>
      </div>
    </section>
    <div class="upper-aside">
    <section id="battery-status" class="collection-panel" aria-labelledby="battery-title" hidden>
    <div class="section-kicker"><h2 id="battery-title">Battery</h2><button id="battery-refresh" class="secondary" type="button">Refresh</button></div>
    <p id="battery-health" role="status"></p><p>State of charge: <strong id="battery-soc">Unavailable</strong><br>
    Charging: <strong id="battery-charge">Unavailable</strong><br>Discharging: <strong id="battery-discharge">Unavailable</strong><br>
    Inverter-reported export: <strong id="battery-export">Unavailable</strong></p><p id="battery-history-note" class="note"></p>
    <h3>Battery savings estimate</h3><p>Known estimated savings: <strong id="battery-savings-total">Unavailable</strong><br>
    Accumulated grid export: <strong id="battery-savings-export-energy">Unavailable</strong><br>Estimated export value: <strong id="battery-savings-export-value">Unavailable</strong><br>
    Net ROI: <strong id="battery-savings-roi">Unavailable</strong><br>Remaining to pay back: <strong id="battery-savings-remaining">Unavailable</strong><br>
    Estimated countdown: <strong id="battery-savings-countdown">Unavailable</strong><br>Estimated breakeven: <strong id="battery-savings-date">Unavailable</strong></p>
    <p id="battery-savings-status" class="note" role="status">Loading savings...</p>
    <details id="battery-savings-details"><summary>Battery savings details</summary>
    <p id="battery-savings-results" class="note"></p>
    <p class="note">Estimates savings from peak-rate household battery use. When enabled, supplier-reported export is included, assuming grid-only battery charging and no solar. Known charge costs are allocated to discharged energy using the configured efficiency. Historical export charging costs may be unavailable. Supplier payments are estimates, not confirmed payments. ROI is (savings minus investment) / investment; forecasts are not guaranteed.</p>
    </details>
    <details><summary>Battery samples in selected window</summary><div class="table-scroll"><table><thead><tr><th scope="col">Time</th><th scope="col">State of charge</th><th scope="col">Charge power</th><th scope="col">Discharge power</th><th scope="col">Inverter export power</th><th scope="col">Inverter import power</th></tr></thead><tbody id="battery-readings"></tbody></table></div></details></section>
    </div>
    </div>
    <section class="collection-panel" aria-labelledby="export-title">
      <div class="section-kicker"><h2 id="export-title">Grid export</h2><button id="export-refresh" class="secondary" type="button">Refresh</button></div>
      <label>Export date<input id="export-date" type="date"></label>
      <p>Reported export: <strong id="export-energy">Unavailable</strong><br>Estimated export value: <strong id="export-value">Unavailable</strong></p>
      <p id="export-status" class="note" role="status">Loading supplier readings...</p>
      <div class="table-scroll"><table><thead><tr><th scope="col">Half-hour</th><th scope="col">Exported</th><th scope="col">Export rate</th><th scope="col">Estimated value</th></tr></thead><tbody id="export-slots"></tbody></table></div>
      <p class="note">Supplier half-hour readings can arrive later. Values use published export rates and are estimates, not confirmed payments. Missing readings are not zero.</p>
    </section>
    <div class="status-band">
    <section id="ev-status" class="ev-status ev-panel" aria-labelledby="ev-status-title" hidden>
      <div class="ev-observed"><div class="section-kicker"><h2 id="ev-status-title">EV charger</h2><span class="ev-kicker-tag">02 / Observed</span></div><div class="ev-badges" role="status"><span id="ev-plug"></span><span id="ev-charging"></span></div></div>
      <div class="ev-planned"><div class="section-kicker"><h3>Planned charging windows</h3><span class="planned-tag">Planned &mdash; Not Observed History</span></div><p id="ev-plan-note" class="note"></p><ul id="ev-windows"></ul></div>
    </section>
    <section class="collection-panel" aria-labelledby="collection-title"><div class="section-kicker"><h2 id="collection-title">Collection health</h2><span class="eyebrow-inline">TELEMETRY</span></div><p id="collector-health">Connecting...</p><p id="stream-health"></p><small id="upstream-health"></small>
    <p id="home-assistant-health">Ohme via Home Assistant: disabled</p></section>
    </div>
    <section id="history" class="chart-band"><div class="section-heading"><div><p class="eyebrow">03 / OBSERVED DEMAND</p><h2>Demand, in detail</h2></div><select id="history-device" aria-label="Historical meter"></select></div>
    <div id="chart" aria-label="Demand history chart"></div>
    <div class="graph-controls">
    <label class="check switch"><input id="analysis-basis" type="checkbox" role="switch" aria-describedby="analysis-basis-note">Exclude EV charging</label>
    <label class="check switch"><input id="graph-auto-refresh" type="checkbox" role="switch" aria-describedby="graph-refresh-status">Auto-refresh graph</label>
    <button id="refresh-graph" class="secondary" type="button">Refresh graph</button></div>
    <p id="analysis-basis-note" class="note"></p>
    <p id="graph-refresh-status" class="note" role="status"></p>
    <div class="presets"><button data-minutes="5">5 min</button><button data-minutes="15">15 min</button><button data-minutes="30">30 min</button><button data-minutes="60">1 hour</button><button data-minutes="720">12 hours</button><button data-minutes="1440">24 hours</button><button data-minutes="10080">7 days</button><button data-minutes="43200">30 days</button></div>
    <div class="window-navigation" role="group" aria-label="Time window navigation">
    <button id="previous-window" class="secondary" type="button" aria-label="Previous time window">&lt;</button>
    <span id="window-mode" class="note"></span>
    <button id="next-window" class="secondary" type="button" aria-label="Next time window">&gt;</button></div>
    <form id="range" class="range"><label>From (browser local time)<input id="from" type="datetime-local" step="1" required></label>
    <label>To (browser local time)<input id="to" type="datetime-local" step="1" required></label><button>Apply custom range</button></form>
    <p id="analysis-status" role="status"></p>
    <button id="recover-history" class="secondary" type="button" aria-describedby="recovery-help recovery-status" disabled>Recover missing readings</button>
    <p id="recovery-help" class="note"></p>
    <div id="recovery-feedback" class="recovery-feedback" role="status" aria-live="polite" aria-atomic="true" hidden>
    <div class="recovery-heading"><span id="recovery-spinner" class="recovery-spinner" aria-hidden="true" hidden></span><strong id="recovery-state"></strong></div>
    <p id="recovery-status" class="note"></p></div>
    <div id="ev-recovery-controls" hidden>
    <button id="recover-ohme" class="secondary" type="button" aria-describedby="ev-recovery-help ev-recovery-status" disabled>Recover Ohme history</button>
    <p id="ev-recovery-help" class="note">Requests recorded Ohme power from Home Assistant for the selected window, within raw retention and at most 31 days. The newest three minutes are excluded. Home Assistant must still retain the records; purged or unrecorded history cannot be restored. Live collection continues independently.</p>
    <p id="ev-recovery-status" class="note" role="status" aria-live="polite"></p></div>
    <div id="battery-recovery-controls" hidden>
    <button id="recover-battery" class="secondary" type="button" aria-describedby="battery-recovery-help battery-recovery-status" disabled>Recover battery history</button>
    <p id="battery-recovery-help" class="note">Requests available FoxESS samples for the selected window (within raw retention and at most 31 days), independently of Octopus recovery. The newest three minutes are excluded. History may be incomplete and shares the FoxESS API allowance.</p>
    <p id="battery-recovery-status" class="note" role="status" aria-live="polite"></p></div>
    <div class="chart-indicators" aria-label="Visible chart indicators"><span id="off-peak-key" class="off-peak-key" hidden>Household off-peak slot</span><span id="bonus-key" class="bonus-key" hidden>Estimated EV bonus slot</span><span id="charging-key" class="charging-key" hidden>Observed EV charging</span><span id="unresolved-key" class="unresolved-key" hidden>Unresolved rate</span><span id="threshold-key" class="threshold-key" hidden>6 kW threshold</span></div>
    <p id="off-peak-status" class="note"></p>
    <p id="ev-chart-status" class="note"></p>
    <p id="export-chart-status" class="note" role="status"></p>
    <details id="charging-details" hidden><summary>EV charging and bonus-rate periods</summary><p id="charging-details-note" class="note"></p><div class="table-scroll"><table><thead><tr><th scope="col">Evidence / rate</th><th scope="col">From</th><th scope="col">To</th><th scope="col">Household rate including VAT</th></tr></thead><tbody id="charging-periods"></tbody></table></div></details>
    <p class="note">Gaps are unknown, not zero. Incomplete bucket means are not drawn. Chart timestamps use your browser timezone. Peaks are sampled; short surges may be missed.</p>
    </section><section id="inverters" class="inverters-band"><div class="section-heading"><div><p class="eyebrow">04 / REFERENCE COMPARISON</p><h2>Explore inverter sizing</h2></div><span id="inverter-window" class="local-badge">SELECTED WINDOW</span></div>
    <div class="table-scroll"><table><thead><tr><th scope="col">Inverter rating</th><th scope="col">Observed time above</th><th scope="col">Energy while above</th><th scope="col">Excess energy</th><th scope="col">Estimated cost while above</th><th scope="col">Estimated excess cost</th></tr></thead><tbody id="thresholds"></tbody></table></div>
    <p id="pricing-note" class="note"></p>
    <p class="note">Threshold results include scheduled peak hours only; estimated EV bonus slots do not change the schedule. Energy while above includes the whole load during those periods. Excess energy includes only demand beyond the rating. Grid import can understate household demand when solar or a battery supplies power. The 6 kW comparison is not a G98/G99 compliance assessment.</p>
    <div id="daily-peaks" aria-labelledby="days-label"><h3 id="days-label">Daily sampled peaks</h3><p id="days-status" class="note"></p><div class="table-scroll"><table aria-describedby="days-status"><thead><tr><th scope="col">Local date</th><th scope="col">Peak demand</th><th scope="col">Coverage</th><th scope="col">Estimated excess cost above 6 kW</th></tr></thead><tbody id="days"></tbody></table></div></div></section>
    </main><main id="settings-page" hidden><section id="settings-section"><div class="page-heading"><div><p class="eyebrow">CONNECTION &amp; COLLECTION</p><h1>Settings</h1></div></div><form id="settings"><div class="settings-grid">
    <label>Octopus account number<input id="account" autocomplete="off" maxlength="64" placeholder="A-..."></label>
    <label>Electricity meter<select id="device"></select><small>Test account connectivity to discover meters.</small></label>
    <label>Replace Octopus API key<input id="key" type="password" autocomplete="new-password" maxlength="512"><small id="key-status"></small></label>
    <label>Polling interval (seconds)<input id="interval" type="number" min="30" max="3600" required></label>
    <label>Display / calendar timezone<input id="timezone" required></label>
    <div><label class="check"><input id="enabled" type="checkbox">Enable polling</label><label class="check"><input id="clear-key" type="checkbox">Clear saved API key (disable polling and tariff pricing first)</label></div></div>
    <div class="polling-controls settings-polling"><div class="section-heading"><h2>Live polling</h2><button id="toggle-polling" type="button">Start polling</button></div><p id="polling-status" role="status"></p><p id="polling-help" class="note"></p></div>
    <h2 class="settings-subheading">Tariff pricing</h2>
    <label class="check"><input id="tariff-enabled" type="checkbox">Estimate costs using Octopus tariff pricing</label>
    <p class="note">Save your Octopus account and meter first, then fetch their household import rates. Enable and save to refresh prices automatically every six hours, independently of meter polling. Prices include VAT and exclude standing charges. Both the whole load while above 6 kW and only the excess energy are priced at their applicable time-based rates.</p>
    <label>Prioritise Savings start date (UK local date)<input id="ev-savings-from" type="date" min="1970-01-01" aria-describedby="ev-savings-help"></label>
    <p id="ev-savings-help" class="note">Optional: entering a date confirms all Ohme charging from that date uses Intelligent Octopus Go Prioritise Savings, with no Max/Boost charging. Recorded positive charger power then earns an estimated whole-half-hour household off-peak rate, in both analysis modes. Leave blank to use published schedules only. Clear this assumption if charging policy or charger changes. Missing EV history leaves daytime costs unavailable where eligibility is unknown. Fetch pricing again after upgrading to cache dated daytime and night prices. Estimates are not supplier-confirmed billing or battery savings.</p>
    <button id="tariff-fetch" class="secondary" type="button">Fetch Octopus pricing</button>
    <p id="tariff-status" role="status">Loading tariff pricing...</p>
    <div class="table-scroll"><table><caption>Known household rates in the next 24 hours (browser local times; future bonus slots are not guaranteed)</caption><thead><tr><th scope="col">Band</th><th scope="col">Unit rate including VAT</th><th scope="col">From</th><th scope="col">To</th></tr></thead><tbody id="tariff-rates"></tbody></table></div>
    <h2 class="settings-subheading">Ohme via Home Assistant</h2><div class="settings-grid">
    <label><span id="ha-url-label">Home Assistant URL</span><input id="ha-url" aria-labelledby="ha-url-label" aria-describedby="ha-url-help" type="url" maxlength="512" placeholder="http://homeassistant.local:8123"><small id="ha-url-help">Use an address reachable from this app's container. HTTPS is recommended; HTTP sends the token unencrypted. Redirects are not followed.</small></label>
    <label><span id="ha-entity-label">Ohme power entity</span><input id="ha-entity" aria-labelledby="ha-entity-label" aria-describedby="ha-entity-help" maxlength="255" placeholder="sensor.ohme_home_pro_power"><small id="ha-entity-help">Power sensor in W or kW, recorded in Home Assistant history.</small></label>
    <label><span id="ha-token-label">Replace Home Assistant access token</span><input id="ha-token" aria-labelledby="ha-token-label" aria-describedby="ha-token-status" type="password" autocomplete="new-password" maxlength="4096"><small id="ha-token-status"></small></label>
    <div><label class="check"><input id="ha-enabled" type="checkbox">Collect Ohme power history</label><label class="check"><input id="ha-clear-token" type="checkbox">Clear saved Home Assistant token (disable EV collection first)</label></div></div>
    <p class="note">Collection runs independently every 60 seconds and gradually recovers the configured lookback (default: one day). EV exclusion uses joint meter / Ohme coverage within raw retention, omitting the minute either side of recorded charging starts/stops; it is an estimate, not total household load. Tokens stay in the backend database and private backups. Home Assistant must record this entity.</p>
    <h2 class="settings-subheading">FoxESS battery</h2><div class="settings-grid">
    <label>Inverter serial number<input id="foxess-serial" maxlength="128" autocomplete="off"></label>
    <label>Replace FoxESS API key<input id="foxess-key" type="password" maxlength="512" autocomplete="new-password"><small id="foxess-key-status"></small></label>
    <div><label class="check"><input id="foxess-enabled" type="checkbox">Collect FoxESS readings</label><label class="check"><input id="foxess-clear-key" type="checkbox">Clear saved FoxESS key (disable collection first)</label></div></div>
    <p class="note">Read-only collection every five minutes. Other FoxESS applications share the vendor API allowance. The key is stored in the private database and backups. Data can be delayed or incomplete.</p>
    <div class="actions"><button id="settings-save" type="submit">Save settings</button><button id="test" class="secondary" type="button">Test connectivity</button><button id="ha-test" class="secondary" type="button">Test Home Assistant</button></div><p class="note">Testing connectivity does not save settings or start polling. Save your meter settings, then use Start polling above or save with Enable polling checked.</p><p id="test-result" role="status"></p><p id="ha-test-result" role="status"></p></form>
    <section><h2 class="settings-subheading">Battery savings</h2><form id="battery-savings-form"><div class="settings-grid">
    <label>Battery investment (£)<input id="battery-investment" type="number" min="0.01" max="100000000" step="0.01" required></label>
    <label>Opening savings (£)<input id="battery-opening" type="number" min="-100000000" max="100000000" step="0.01" value="0" required></label>
    <label>Battery installation date<input id="battery-start" type="date" required></label>
    <label>Usable battery capacity (kWh)<input id="battery-capacity" type="number" min="0.001" max="10000" step="0.001" required></label>
    <label>Round-trip efficiency (%)<input id="battery-efficiency" type="number" min="0.01" max="100" step="0.01" required></label></div>
    <label class="check"><input id="battery-include-export" type="checkbox">Include all grid export in battery ROI (no solar or other export source)</label>
    <p class="note">Dates start at midnight in Europe/London. Capacity is the usable discharge-equivalent energy at 100% state of charge. Changing the date, capacity or efficiency requires restarting tracking and removes archived totals. Only retained or recoverable history can be recalculated. Opening savings must be from before the start date.</p>
    <div class="actions"><button type="submit">Save battery savings</button><button id="battery-savings-reset" class="secondary" type="button">Restart savings tracking</button></div><p id="battery-savings-settings-status" role="status"></p></form></section></section>
    </main><main id="daily-page" hidden aria-label="Daily energy analysis"></main>
    <main id="diagnostics-page" hidden><section><div class="page-heading"><div><p class="eyebrow">COLLECTION &amp; RECOVERY</p><h1>Collection history</h1></div></div>
    <p class="note">Meter collection and recovery events, plus application warnings and errors, recorded from this version onward. Up to 10,000 events or 30 days are retained. Earlier container logs are not included. Exception details and credentials are not stored.</p>
    <div class="actions"><button id="diagnostics-refresh" type="button">Refresh</button><button id="diagnostics-older" type="button" class="secondary" disabled>Load older</button></div>
    <p id="diagnostics-status" role="status"></p><div class="table-scroll"><table><thead><tr><th scope="col">Time</th><th scope="col">Level</th><th scope="col">Source</th><th scope="col">Event</th></tr></thead><tbody id="diagnostics-events"></tbody></table></div></section></main>
    <footer>${versionMarkup}Local storage. No third-party dashboard services. Keep backups private: they contain your API key and any saved Home Assistant token.</footer></div></div></div>`;
  fillSettings(); setRange(1440); fillAutoRefresh();
  bindThemeToggle();
  void loadTariff();
  void loadExport();
  void loadBatterySavings();
  element<HTMLFormElement>("battery-savings-form").oninput = () => { batterySavingsFormDirty = true; };
  element("battery-refresh").onclick = () => { void loadBattery(); };
  element("export-refresh").onclick = () => { void loadExport(); };
  element("export-date").onchange = () => { void loadExport(); };
  dailyPage = new DailyPage(element("daily-page"), () => config, showError);
  element("diagnostics-refresh").onclick = () => { void loadDiagnostics(); };
  element("diagnostics-older").onclick = () => { void loadDiagnostics(true); };
  window.onhashchange = route; route();
  chart = new DemandChart(element("chart"), visible => {
    element("off-peak-key").hidden = !visible.offPeak;
    element("bonus-key").hidden = !visible.bonus;
    element("charging-key").hidden = !visible.charging;
    element("unresolved-key").hidden = !visible.unresolved;
    element("threshold-key").hidden = !visible.threshold;
  }, setCustomWindow);
  if (authenticationRequired) {
    element("logout").onclick = async () => {
      try { await api("/api/auth/logout", {}); renderLogin(); } catch (error) { showError(error); }
    };
  }
  element<HTMLFormElement>("range").onsubmit = event => {
    event.preventDefault();
    setCustomWindow(new Date(element<HTMLInputElement>("from").value), new Date(element<HTMLInputElement>("to").value));
  };
  for (const button of document.querySelectorAll<HTMLButtonElement>("[data-minutes]")) {
    button.onclick = () => { setRange(Number(button.dataset.minutes)); clearMessage(); void refresh(); };
  }
  element("history-device").onchange = () => { clearMessage(); void refresh(); };
  element("analysis-basis").onchange = () => { clearMessage(); void refresh(); };
  element("previous-window").onclick = () => shiftWindow(-1);
  element("next-window").onclick = () => shiftWindow(1);
  element("refresh-graph").onclick = () => {
    if (followLatest && selectedMinutes) setRange(selectedMinutes);
    else void loadBattery();
    clearMessage(); void refresh();
  };
  element<HTMLInputElement>("graph-auto-refresh").onchange = () => {
    autoRefresh = element<HTMLInputElement>("graph-auto-refresh").checked;
    if (!autoRefresh && pendingAutomatic) pending?.abort();
    fillAutoRefresh();
    if (autoRefresh) {
      if (followLatest && selectedMinutes) setRange(selectedMinutes);
      clearMessage(); void refresh();
    }
  };
  element<HTMLButtonElement>("recover-history").onclick = async () => {
    if (!recoveryRange) return;
    const current = generation;
    recoveryBusy = true; recoveryRequestError = ""; fillRecovery(); clearMessage();
    showRecovery("requesting", "Requesting historical recovery for the selected range...");
    try {
      const queued = await api<RecoveryStatus>("/api/recovery", {
        ...recoveryRange, expected_revision: config.revision,
      });
      if (current !== generation) return;
      recoveryPending = true;
      if (recoveryHealth) recoveryHealth = {
        ...recoveryHealth, recovery_state: queued.state, recovery_pending: true,
        recovery_active: false, recovery_cursor_at: queued.from,
        recovery_target_at: queued.to, recovery_error: null,
      };
      showRecovery(recoveryConnected ? "queued" : "disconnected",
        `Recovery queued: ${new Date(queued.from).toLocaleString()} to ${new Date(queued.to).toLocaleString()}. Existing pending work is retained; missing readings will be retried in fifteen-minute chunks.${recoveryConnected ? "" : " Live status updates are disconnected; progress is unknown until reconnection."}`);
    } catch (error) {
      if (current === generation) {
        recoveryRequestError = error instanceof Error ? error.message : "Historical recovery could not be requested.";
        if (recoveryHealth && recoveryConnected) updateRecovery(recoveryHealth);
        else if (recoveryPending) showRecovery("disconnected",
          `Recovery request error: ${recoveryRequestError} Existing queued recovery may still be running, but progress is unknown until live status updates reconnect.`);
        else showRecovery("error", recoveryRequestError);
        showError(error);
      }
    } finally {
      if (current === generation) { recoveryBusy = false; fillRecovery(); }
    }
  };
  element<HTMLButtonElement>("recover-ohme").onclick = async () => {
    const current = generation, revision = config.revision, epoch = evConfigEpoch;
    evRecoveryBusy = true; evRecoveryError = ""; showEVRecovery();
    evRequestId++;
    window.clearTimeout(evPollTimer); evPollTimer = undefined;
    try {
      const queued = await api<EVRecovery>("/api/home-assistant/recovery", {
        from: viewRange.from.toISOString(), to: viewRange.to.toISOString(),
        expected_revision: revision,
      });
      if (current !== generation || epoch !== evConfigEpoch) return;
      evRecovery = queued;
      if (queued.state === "complete") {
        analysisDirty = true;
        if (!dailyVisible) await refresh();
      }
      await refreshEVRecovery();
    } catch (error) {
      if (current !== generation || epoch !== evConfigEpoch) return;
      if (error instanceof ApiError && error.status === 401) { showError(error); return; }
      evRecoveryError = `Ohme recovery request failed: ${error instanceof Error ? error.message : "Request failed"}.`;
      if (evRecovery?.state === "pending") {
        evPollTimer = window.setTimeout(() => { void refreshEVRecovery(); }, 5000);
      }
    } finally {
      if (current === generation && epoch === evConfigEpoch) { evRecoveryBusy = false; showEVRecovery(); }
    }
  };
  element<HTMLButtonElement>("recover-battery").onclick = async () => {
    const current = generation;
    batteryRecoveryBusy = true; batteryRequestError = ""; showBatteryRecovery();
    window.clearTimeout(batteryPollTimer); batteryPollTimer = undefined;
    try {
      const queued = await api<BatteryRecovery>("/api/battery/recovery", {
        from: viewRange.from.toISOString(), to: viewRange.to.toISOString(),
        expected_revision: config.revision,
      });
      if (current !== generation) return;
      batteryRecovery = queued;
      batteryStatusReady = true;
      showBatteryRecovery();
      await loadBattery();
    } catch (error) {
      if (current !== generation) return;
      if (error instanceof ApiError && error.status === 401) { showError(error); return; }
      batteryRequestError = `Battery recovery request failed: ${error instanceof Error ? error.message : "Request failed"}.`;
      showBatteryRecovery();
      scheduleBatteryRecovery();
    } finally {
      if (current === generation) { batteryRecoveryBusy = false; showBatteryRecovery(); }
    }
  };
  element<HTMLButtonElement>("toggle-polling").onclick = () => {
    void savePolling({ polling_enabled: !config.polling_enabled });
  };
  element<HTMLFormElement>("settings").onsubmit = async event => {
    event.preventDefault(); clearMessage();
    const data: Record<string, unknown> = { ...draft(), expected_revision: config.revision,
      polling_enabled: element<HTMLInputElement>("enabled").checked,
      poll_interval_seconds: Number(element<HTMLInputElement>("interval").value),
      display_timezone: element<HTMLInputElement>("timezone").value.trim(),
      home_assistant_url: element<HTMLInputElement>("ha-url").value.trim() || null,
      home_assistant_entity: element<HTMLInputElement>("ha-entity").value.trim() || null,
      home_assistant_enabled: element<HTMLInputElement>("ha-enabled").checked,
      tariff_pricing_enabled: element<HTMLInputElement>("tariff-enabled").checked,
      ev_savings_from: element<HTMLInputElement>("ev-savings-from").value || null,
      foxess_serial: element<HTMLInputElement>("foxess-serial").value.trim() || null,
      foxess_enabled: element<HTMLInputElement>("foxess-enabled").checked,
    };
    if (element<HTMLInputElement>("clear-key").checked) data.api_key = null;
    const homeToken = element<HTMLInputElement>("ha-token").value;
    if (homeToken) data.home_assistant_token = homeToken;
    if (element<HTMLInputElement>("ha-clear-token").checked) data.home_assistant_token = null;
    const foxessKey = element<HTMLInputElement>("foxess-key").value;
    if (foxessKey) data.foxess_api_key = foxessKey;
    if (element<HTMLInputElement>("foxess-clear-key").checked) data.foxess_api_key = null;
    try {
      replaceConfig(await api<Config>("/api/config", data));
      fillSettings(); text("test-result", "Settings saved.");
      await loadTariff();
      await loadBattery();
      await refresh();
    } catch (error) { showError(error); }
  };
  element<HTMLFormElement>("battery-savings-form").onsubmit = async event => {
    event.preventDefault();
    try {
      await api<BatterySavings>("/api/battery/savings", {
        expected_revision: config.revision,
        investment_gbp: element<HTMLInputElement>("battery-investment").value,
        opening_gbp: element<HTMLInputElement>("battery-opening").value,
        start_date: element<HTMLInputElement>("battery-start").value,
        capacity_kwh: element<HTMLInputElement>("battery-capacity").value,
        efficiency_pct: element<HTMLInputElement>("battery-efficiency").value,
        include_export: element<HTMLInputElement>("battery-include-export").checked,
      });
      await loadBatterySavings(true);
    } catch (error) {
      text("battery-savings-settings-status", error instanceof Error ? error.message : "Unable to save battery savings.");
    }
  };
  element<HTMLButtonElement>("battery-savings-reset").onclick = async () => {
    const form = element<HTMLFormElement>("battery-savings-form");
    if (!form.reportValidity() || !window.confirm("Restart savings tracking? This permanently removes the archived savings history. Only currently retained samples can be recalculated.")) return;
    try {
      await api<BatterySavings>("/api/battery/savings", {
        expected_revision: config.revision, reset: true,
        investment_gbp: element<HTMLInputElement>("battery-investment").value,
        opening_gbp: element<HTMLInputElement>("battery-opening").value,
        start_date: element<HTMLInputElement>("battery-start").value,
        capacity_kwh: element<HTMLInputElement>("battery-capacity").value,
        efficiency_pct: element<HTMLInputElement>("battery-efficiency").value,
        include_export: element<HTMLInputElement>("battery-include-export").checked,
      });
      await loadBatterySavings(true);
    } catch (error) {
      text("battery-savings-settings-status", error instanceof Error ? error.message : "Unable to restart battery savings.");
    }
  };
  element<HTMLButtonElement>("tariff-fetch").onclick = async () => {
    const button = element<HTMLButtonElement>("tariff-fetch"); button.disabled = true;
    clearMessage(); text("tariff-status", "Fetching pricing for the saved Octopus account and meter...");
    try {
      showTariff(await api<TariffStatus>("/api/tariff/refresh", { expected_revision: config.revision }));
      await refresh();
    } catch (error) {
      showError(error);
      text("tariff-status", error instanceof Error ? error.message : "Tariff pricing refresh failed.");
    } finally { button.disabled = false; }
  };
  element<HTMLButtonElement>("ha-test").onclick = async () => {
    const button = element<HTMLButtonElement>("ha-test"); button.disabled = true;
    clearMessage(); text("ha-test-result", "Testing Home Assistant without saving...");
    const data: Record<string, unknown> = {
      home_assistant_url: element<HTMLInputElement>("ha-url").value.trim() || null,
      home_assistant_entity: element<HTMLInputElement>("ha-entity").value.trim() || null,
    };
    const token = element<HTMLInputElement>("ha-token").value;
    if (token) data.home_assistant_token = token;
    try {
      const result = await api<{ power_w: number | null; fresh: boolean; history_available: boolean; warnings: string[] }>("/api/home-assistant/test", data);
      text("ha-test-result", [
        `Connected. Power: ${number(result.power_w)} W. Recent history: ${result.history_available ? "available" : "unavailable"}.`,
        ...result.warnings,
      ].join(" "));
    } catch (error) { showError(error); text("ha-test-result", "Home Assistant test did not succeed."); }
    finally { button.disabled = false; }
  };
  element<HTMLButtonElement>("test").onclick = async () => {
    const button = element<HTMLButtonElement>("test"); button.disabled = true;
    clearMessage(); text("test-result", "Testing saved or draft settings (without saving)...");
    try {
      const result = await api<{ devices: Device[]; telemetry_available: boolean; selection_required: boolean; warnings: string[] }>("/api/config/test", draft());
      const selected = element<HTMLSelectElement>("device").value;
      deviceOptions(element<HTMLSelectElement>("device"), result.devices, selected);
      const message = result.telemetry_available ? "Connected; usable telemetry returned." : result.selection_required ? "Account connected. Select an electricity meter and test again." : "Meter accessible, but no usable readings.";
      text("test-result", [message, ...result.warnings].join(" "));
    } catch (error) { showError(error); text("test-result", "Connectivity test did not succeed."); }
    finally { button.disabled = false; }
  };
  connect();
  await refresh();
}

async function start(): Promise<void> {
  try {
    await session();
    await renderDashboard();
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      renderLogin();
      return;
    }
    cleanup();
    root.innerHTML = `<main class="login"><div class="login-brand"><span class="brand-square" aria-hidden="true"></span><p class="eyebrow">HOME ENERGY</p>${themeSwitchMarkup()}</div><h1>Home Energy</h1><p id="message" role="alert"></p><button id="retry">Retry</button></main>`;
    bindThemeToggle();
    showError(error);
    element("retry").onclick = () => { void start(); };
  }
}
void start();
