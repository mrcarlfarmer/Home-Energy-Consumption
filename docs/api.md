# API

The application exposes its current generated schema at `GET /api/openapi.json`, requiring authentication by default. JSON request/response models are implemented with Pydantic; units appear in field names.

## Authentication

Both supplied Portainer stacks enable login for the whole dashboard/API. `APP_ADMIN_USERNAME` defaults to `admin` and accepts 1-64 characters without outer whitespace. Login requires both username and password. Incorrect credentials share the same response and password verification work; invalid usernames do not create sessions. The username is a deployment setting, not a second user account system.

`APP_AUTH_REQUIRED` defaults to `true` and accepts only `true` or `false`. It is a deployment-only setting. Explicit `false` makes configuration, analytics, OpenAPI and SSE accessible without login; **anyone who can reach the app can read data and change settings**. It creates no password hash or authentication cookie, skips password bootstrap and the password watcher, and revokes existing persisted sessions on startup without deleting the saved password hash or application data.

In password-free mode, `GET /api/auth/session` returns `authenticated:false`, `authentication_required:false` and a process-local CSRF token. The frontend opens the dashboard directly and hides Sign out. Send the token as `X-CSRF-Token` with mutations; trusted Origin/Host checks, request limits, redaction and upstream authentication still apply. The CSRF token is not an authentication credential and is available to anyone who can reach this endpoint. It rotates on restart; reload the page before retrying a stale-token rejection. Login and logout return 409 `authentication_disabled`.

The remaining authentication/session behavior below applies when login is enabled. Successful login/session responses include `authentication_required:true`.

`POST /api/auth/login` accepts `{"username":"admin","password":"..."}` and returns a CSRF token while setting an HttpOnly, SameSite=Strict session cookie. HTTPS is the default and adds the Secure flag and HSTS. Explicit `APP_TRANSPORT=http` omits those HTTPS-only protections; the browser connection is then unencrypted. The request must have a configured `Origin` matching the selected transport. Default ports 80/443 are normalized to the browser's port-free Origin form.

`GET /api/auth/session` returns the current CSRF token. Send it as `X-CSRF-Token` with all subsequent mutations. `POST /api/auth/logout` revokes the session; associated SSE streams close at their next session check (within 15 seconds).

Dashboard sessions survive routine application/container restarts and expire 12 hours after sign-in, without sliding renewal. Logout and password reset revoke persisted sessions. Upgrading from the original memory-only session store requires one new sign-in.

## Configuration

| Endpoint | Contract |
|---|---|
| `GET /api/config` | Redacted configuration, revision, `has_api_key`, device labels and fixed thresholds |
| `GET /api/export/today` | Supplier-reported export half-hours for today, or an optional `date=YYYY-MM-DD`, in the configured timezone, with estimated outgoing value |
| `GET /api/export/history` | Supplier-reported export half-hours overlapping `from`/`to`, for the active `device_id`, up to 31 days |
| `POST /api/config` | Partial update with mandatory `expected_revision`; returns new redacted configuration |
| `POST /api/config/test` | Optional draft key/account/device; absent fields use saved settings, no configuration/readings are saved |
| `POST /api/home-assistant/test` | Optional draft `home_assistant_url`, `home_assistant_token`, `home_assistant_entity`; checks current power and recent history without saving |

Writable settings: `api_key`, `account_number`, `active_device_id`, `polling_enabled`, `poll_interval_seconds` (30-3,600), `display_timezone` (IANA), `tariff_pricing_enabled` (default false). Omitted key preserves it, nonempty string replaces it, null clears it only with polling and tariff pricing disabled. Optimistic revision conflicts return 409. Saving syntactically valid settings does not silently initiate a connectivity test.

The export report queries Octopus on demand using the saved account and API key.
It requires one unambiguous export meter and a single-register outgoing tariff.
Only completed supplier-reported half-hours are counted; missing or delayed
readings are not zero. The coverage counts identify incomplete days. The value
uses published outgoing rates and is an estimate, not a confirmed payment;
unpriced exported slots make the daily total value unavailable. The daily
report is fetched on demand and is independent of sampled inverter export power.
When battery savings tracking is configured, export history is collected
separately and persisted; the graph history endpoint uses the stored intervals.
Export history includes reported zero-energy slots, excludes incomplete slots,
and does not fill missing half-hours. Without a configured tracker it is fetched
on demand without rates.

The configured polling interval defaults to 300 seconds. Upstream throttling can
temporarily increase the effective interval shared by live and recovery requests;
the saved setting is not changed. The health response reports the next attempt.

Optional EV settings are `home_assistant_url` (HTTP(S), no URL credentials/query/
fragment), `home_assistant_entity` (`sensor.*`, power in W or kW),
`home_assistant_token`, and `home_assistant_enabled`. Enabled EV collection
requires URL, token, entity and an active meter. Omitted token preserves it;
nonempty string replaces it; null clears it only with EV collection disabled.
`GET /api/config` returns URL/entity/enabled and `has_home_assistant_token`, never
the token itself. Changing URL, entity or meter selects a separate EV history
identity; token rotation does not discard that history.

Optional `ev_savings_from` is a validated `YYYY-MM-DD` date or null (default).
Setting it confirms all Ohme charging from that Europe/London date uses
Intelligent Octopus Go Prioritise Savings, never Max/Boost or charging beyond
the allowance. It requires a configured power URL/entity and meter. Null disables
bonus inference. Account/meter or EV URL/entity changes clear it unless it is
explicitly supplied again in the update. It does not enable collection or pricing.

The Home Assistant test returns `power_w`, `reported_at`, `fresh`,
`history_available` and `warnings`. It shares the local 45-second connectivity
test cooldown. Only read-only requests are sent to the configured host, redirects
are refused and TLS verification is enabled. Upstream authorization failure is
422, not a local-session 401. The current sensor must report within two minutes
for background collection to extend recent coverage. When Home Assistant's
cached REST timestamp is stale, a read-only `POST /api/template` retrieves the
power and timestamp together from the current state; Home Assistant requires an
administrator token for this fallback. A denied freshness check is reported as
`home_assistant_freshness_access_denied`, and no coverage is inferred. To avoid
repeated failed logins, the app does not retry the denied template request until
settings are saved; it continues checking the normal state and can recover when
that timestamp becomes fresh. Older Home Assistant versions without
`last_reported` continue to use `last_updated`.

The test discovers all accessible electricity meter candidates. With no selected device it returns `selection_required:true`; with an accessible but empty meter it returns `telemetry_available:false`. It shares the upstream rate governor and can return 429 with a retry time.

The test endpoint also enforces a 45-second local cooldown before any upstream authentication/discovery calls, preventing repeated clicks from exhausting those fields' quotas.

A successful test of the already saved account/key/device resumes an error-paused collector only if polling was already enabled. Draft tests never replace saved settings or enable disabled collection. Malformed telemetry is rejected; stale source readings are reported as warnings.

## FoxESS battery samples

`GET /api/battery` returns the independent FoxESS collector health, latest
retained sample, recovery status and up to 5,000 timestamped power/SOC samples
for the configured serial. It defaults to the past 24 hours; supply both
timezone-aware RFC3339 `from` and `to` for another half-open range of at most
31 days. `retained_from` reports the current raw retention boundary, and
`truncated` indicates that only the newest 5,000 samples in the range are shown.
Missing values are null, not zero. Collection is disabled by default and uses a
five-minute polling interval. Realtime samples over 15 minutes old are rejected
as stale.

`POST /api/battery/savings` accepts `expected_revision`, `investment_gbp`,
`opening_gbp`, `start_date` (ISO date at midnight Europe/London),
`capacity_kwh` (usable discharge-equivalent capacity), `efficiency_pct`
(round-trip percentage) and optional `include_export`. Set `include_export`
only when all grid export can be attributed to the battery; it defaults to
false for existing and new trackers. Omitting it preserves the saved choice.
FoxESS collection, tariff pricing, an account and meter
must be enabled/saved. Changing the date, capacity or efficiency, or converting
a legacy tracker, requires explicit `reset: true`, which discards the old archive.
Only retained history can be recalculated. A changed battery or account/meter
produces a 409 unless explicitly reset. Normal session, CSRF and Origin
protections apply.

`GET /api/battery/savings` returns `configured`, and when configured the
investment, opening balance, start, available priced energy/costs, estimated
known savings, net ROI, remaining amount, sample and price coverage, estimated
countdown in days and UTC breakeven timestamp, and `attribution_incomplete`.
`forecast_note` describes the forecast basis or why payback cannot be projected.
Export fields include accumulated `export_kwh`, known `export_value_gbp`, known
`export_charge_cost_gbp`, available/priced/expected slot counts, an incomplete
flag, latest collection error and last successful collection time. Unknown export prices and charging costs
are excluded rather than treated as known zero. When export is included, ROI
and tracked savings include known export value less allocated export charging
cost; figures are incomplete if evidence is missing.
The forecast requires at least seven elapsed days and usable tariff, EV and
export evidence for at least 80% of elapsed tracking time. When export is
included, at least 80% of completed supplier intervals must also be priced.
`price_coverage_pct`
still reports evidence as a share of observed battery time. Values needing
unavailable pricing or a positive savings rate are null. `available: false`
with a warning indicates an identity mismatch; without a warning it indicates
no priced intervals. Figures use the assumptions and limitations documented in
[battery savings methodology](analytics-methodology.md#battery-savings-and-payback).

`POST /api/battery/recovery` accepts `expected_revision`, RFC3339 `from` and
`to` and returns 202 with the queued recovery status. It requires the normal
authenticated session, CSRF/Origin protections and enabled FoxESS collection,
but does not require Octopus polling. The range is limited to retained raw
history and 31 days; the newest three minutes are excluded. A boundary within
one minute of the retention cutoff is clipped. Pending or paused work for the
same serial is merged rather than discarded. Revision conflicts return 409,
invalid ranges or disabled FoxESS collection return 422, and storage pressure
returns 507.

`GET /api/battery/recovery` returns `enabled`, `config_revision` and the
recovery status for the configured serial. The status includes `state`, `from`,
`cursor`, `to`, `samples_received`, `empty_windows`, `expired`, `error_code`,
`retry_at` and `last_attempt_at`. It is also included in `GET /api/battery`.
The persisted worker queries FoxESS in windows no longer than 24 hours and
shares a rate governor with realtime collection, including vendor `Retry-After`
cooldowns. Temporary errors back off across restarts; permanent errors pause
recovery until another request. Disabling
collection retains pending work until it is enabled again. `samples_received`
counts returned sample timestamps, not necessarily newly inserted rows;
overlapping data only fills missing fields. Empty responses and a completed
pass do not prove complete coverage, and samples that expire while the job runs
are not reinserted.

Settings `foxess_serial`, `foxess_api_key` and `foxess_enabled` use the existing
revision-protected configuration endpoint. Omitted key preserves it, null clears
it only when collection is disabled. `GET /api/config` returns only
`has_foxess_api_key`, never the secret. The integration only sends read requests;
no inverter controls are used.

## Historical gap recovery

`POST /api/home-assistant/recovery` accepts `expected_revision`, RFC3339 `from`
and `to`, returning 202 with `state`, `from`, `cursor`, `to`,
`incomplete_windows`, `expired`, `error_code`, `retry_at` and `worker_error`.
`GET /api/home-assistant/recovery` returns `enabled`, `config_revision` and
`recovery` (null before a request), scoped to the configured URL, power entity
and active meter. Normal session, CSRF and Origin protections apply.
Ohme collection must be enabled with an active meter; Octopus polling is not
required. Revision conflicts return 409, disabled collection or invalid ranges
return 422, and storage pressure returns 507.

Requests must fall within raw retention and span at most 31 days. The newest
three minutes are excluded and a start within one minute of the retention
cutoff is clipped. Pending or paused work is merged. A separate persisted worker
requests Home Assistant Recorder history in fifteen-minute chunks, with a
fifteen-second pause between requests. Temporary errors back off across
restarts; permanent errors pause until another request. Disabling collection
retains work for re-enabling. Recovery does not depend on fresh current power.
Data and progress commit together, and source/settings changes invalidate
in-flight writes. Unavailable responses do not erase retained known power.
`incomplete_windows` counts queried windows containing unavailable evidence,
not necessarily remaining gaps. Completion means the pass finished, not that
Home Assistant retained every record. No Ohme cloud session import or invented
power readings are used.

`POST /api/recovery` accepts `expected_revision`, `device_id`, RFC3339 `from`
and `to`, and returns 202 with `device_id`, actual queued `from`/`to`, and
`state:"pending"`. It requires the authenticated session/CSRF/Origin protections
and saved, enabled polling for the active meter. It does not change configuration,
start polling or use credential drafts.

Requests are limited to retained raw history and at most 31 days back. A boundary
within one minute of the retention cutoff is clipped to it to accommodate request
latency. The newest three minutes are excluded to allow for telemetry publication.
Pending/paused work is merged with the requested range rather than lost.
Revision conflicts return 409, disabled polling/unsupported ranges/meters return
422, storage pressure returns 507, and concurrent/repeated requests return 429
with `Retry-After` (60-second local cooldown).

The existing collector processes the persistent cursor, skipping fully supported
leading fifteen-minute windows without upstream calls. The remaining range is
requested in one call (up to 31 days) and processed locally in windows; oversized
responses or rejected old ranges fall back to smaller requests. Calls use the shared telemetry governor
and alternate with live collection. SSE health and
`GET /api/storage` expose progress, pauses and unavailable windows. Successful
repairs reconcile old gap records; incomplete/empty/aged-out responses remain
explicitly unresolved. This retries meter history only, not Home Assistant history.

## Collection history

`GET /api/diagnostics` requires the normal session and returns newest-first
collection/recovery events and application warnings/errors. Use `limit` (1–100)
and the last event's `id` as `before` to page backwards. `dropped` counts events
that could not be recorded since this process started. Events are retained for up
to 30 days and 10,000 entries. The log starts with this version; it does not
import earlier container logs. Exception details and credentials are omitted.

## Tariff pricing

`GET /api/tariff` returns enabled/state/error status, fetch time, cached range,
current tariff name/code/schedule, household rate intervals covering the next
24 hours, and estimate warnings. Each rate has RFC3339 `from`/`to`, `band` and
`pence_per_kwh` including VAT. Credentials are never returned.

Optional paired `from`/`to` parameters request cached intervals overlapping a
historical graph range instead (at most 3653 days). Optional `device_id` prevents
the active tariff from being applied to another meter; a mismatch has no rates.
These reads do not fetch upstream data or enable pricing. The graph shades
returned household `ECO7_NIGHT` and separately styled estimated `EV_BONUS`
intervals, never inferring uncached prices.

When `ev_savings_from` is set, the shared effective-rate resolver overlays whole
settlement half-hours earned by recorded positive charger power, under that
explicit assumption. Complete known-zero EV coverage retains an ordinary daytime
rate. Unknown daytime eligibility is omitted from `rates`, never silently
represented by the published day price. Other tariffs and dates before activation
keep their published schedules.

Additional response fields are `adjustment_enabled`, `pricing_revision`,
`ev_coverage_pct` (nullable valid-EV-duration percentage over the relevant tariff
span), `charging` and `unresolved`. The last two are arrays of RFC3339 `from`/`to`
intervals clipped to the query. `charging` contains actual observed events;
`EV_BONUS` rate intervals contain their awarded household periods. A charge
outside the query can establish its rate because the full settlement half-hour
is examined. `unresolved` includes missing EV evidence and inferred bonuses
without dated night prices. Neither future plans nor a known-zero partial slot
guarantee the eventual peak price. Warnings explain assumptions and missing data.

`POST /api/tariff/refresh` accepts `{"expected_revision": N}` and uses only saved
Octopus credentials, account and meter. Fetching does not enable pricing or meter
polling. It returns the same status shape. Authentication, CSRF and trusted-Origin
checks apply. Refreshes are serialized and have a local 60-second cooldown.
Conflicting configuration returns 409; invalid/unsupported tariffs return 422;
busy/throttled requests return 429; retryable upstream failures return 503;
exhausted storage returns 507. Safe error codes identify unsupported schedules,
payment-method-specific feeds, missing rates and upstream errors.

Enabled pricing refreshes every six hours independently of meter collection.
It caches dated household rates over `min(raw_retention_days,31)` days back and
two days ahead, including underlying dated night prices for bonus overlays.
Fetch again after upgrading an older cache to obtain these underlying prices.
Historical agreements are respected. Cache replacement is atomic
and revision-fenced; failed refreshes preserve the previous cache for intervals
it actually covers. Account/meter changes invalidate it; key rotation does not.

## Live stream

`GET /api/telemetry/live` serves native SSE with `snapshot` events, a process-local `id`, five-second retry instruction and heartbeat comments.

Each snapshot contains:

- `device_id`, `data_version`.
- Nullable `reading`: native `read_at`, signed `demand_w`, nonnegative `import_demand_w`, cumulative `consumption_kwh`, quality.
- `health`: collector state, native telemetry freshness, storage state, latest successful API contact, latest reading time, next retry, consecutive failures and sanitized error code.
- Recovery health additionally exposes `recovery_state` (`idle`, `pending`,
  `paused` or `complete`), `recovery_active` (a historical worker request is
  currently in flight), cursor/target, `recovery_last_progress_at` (the latest
  completed or locally skipped chunk), unresolved-window count and recovery
  error. Completion/progress persist across restarts; active work is process-local.
  A complete pass can still have unresolved windows. Storage recovery health
  contains the persistent fields; live snapshots also include `recovery_active`.
- `home_assistant`: independent EV collector state, `power_w`, `reported_at`,
  latest success/retry, sanitized `error_code` and optional backfill cursor.
  `charger` is null before the first live check or while collection is disabled.
  It otherwise includes `checked_at`, the Ohme `status` (null if unavailable),
  `windows` (UTC `start`/`end` pairs for active and future Ohme slots), and a
  sanitized `error_code`. Null windows mean the plan could not be read; an empty
  list means no current or upcoming windows were reported. The live check does
  not write history or change charger settings.

Reconnect always gets the latest complete snapshot, even when a `Last-Event-ID` is supplied. Missed event replay is deliberately not promised. There are at most four clients, one pending snapshot per client and bounded network-send time. Use history for catch-up.

## Analytics

Both endpoints accept `from` and `to` as timezone-aware RFC3339 strings, forming
`[from,to)`, at most 3653 days. Optional `device_id` selects one stored meter;
omission selects the active meter. No cross-meter aggregation occurs.

Both endpoints accept `exclude_ev=true` (default false). This subtracts the
configured Ohme power history before energy/threshold calculations and uses
joint meter/EV coverage. Missing EV data does not fall back to grid-only values.
The sixty seconds before and after each recorded, known charging start/stop are
also unsupported to allow for asynchronous meter/Ohme updates. Adjusted peaks,
energy, threshold totals and costs omit these periods and coverage is reduced;
whole-meter analytics and original bonus-rate eligibility evidence are unchanged.
It is available only for the configured active meter, ranges no longer than raw
retention, and boundaries not older than the raw retention watermark. Unsupported
ranges return 422 with an explicit message. The unadjusted endpoint retains all
existing archive behavior.

Adjusted responses use `method.power_basis=nonnegative_grid_import_excluding_ev`
and `integration=meter_previous_sample_hold_minus_recorded_ev_state_hold_with_start_stop_gaps`.
Daily metrics, chart means, derived peaks and trailing demand all use this basis.
The unchanged live reading remains grid import. Responses warn about recorded-
state estimation, transition gaps and unreported Home Assistant outages.

`GET /api/analytics/summary` additionally accepts `timezone` (default `Europe/London`). It returns observed/requested duration, coverage, estimated import kWh, sampled peak/time, local daily peaks and a single 6 kW threshold:

```json
{
  "threshold_w": 6000,
  "seconds_above": 120,
  "time_above_pct": 100,
  "energy_when_above_kwh": 0.266666666667,
  "excess_energy_kwh": 0.066666666667
}
```

This example represents two fully observed minutes at 8 kW. Null estimates mean insufficient observed duration; a supported zero remains zero. `thresholds` and the configuration's `thresholds_w` remain arrays, each containing only the 6 kW entry. For compatibility, `thresholds` and `pricing` describe **all hours**. The dashboard instead uses `peak_thresholds` and `peak_pricing`, which count only the published `ECO7_DAY` periods. Their values are unavailable when the selected range lacks a complete supported cached day/night schedule or sufficiently detailed retained history. `peak_thresholds.seconds_above` is nullable. Its percentage denominator is observed scheduled peak time, not all observed time.

`GET /api/analytics/daily-peaks` accepts `to`, `timezone`, optional `device_id`
and `exclude_ev`, using the same authentication and analytical query lane.
It returns `device_id`, actual `from`/`to`, `timezone`, five `daily_peaks` rows
with the existing daily-metrics shape plus per-row all-hours `pricing` and scheduled-peak `peak_pricing` estimates, and
`warnings`. These are the five calendar
dates ending at the exclusive `to`; a midnight end includes the preceding day,
not an empty next day. The latest date can be partial. Archived grid resolution
may expand it to a whole day. Missing/expired EV history yields unavailable days
without falling back to whole-meter peaks. The graph displays these rows newest
first independently of its selected duration.

The summary also contains `pricing`: `enabled`, `available`,
`energy_when_above_gbp`, `excess_energy_gbp`, `price_coverage_pct`,
`priced_seconds_above`, `fetched_at`, `warning` and nullable `pricing_revision`. Monetary values are GBP,
using household import rates including VAT and the selected grid/EV-excluded
basis. Both are null unless every observed above-threshold interval is priced.
No observed duration also yields null. Observed periods without exceedance can
legitimately cost zero. Price coverage is above-threshold duration coverage, not
overall meter/EV coverage. Unknown bonus eligibility counts as missing applicable
pricing, not an assumed peak rate. `pricing_revision` combines the configuration
revision, meter/EV data version and tariff fetch timestamp; where present it
matches `/api/tariff` for the same snapshot. The browser retries mismatched
cost/history/indicator revisions. Standing charges and account-specific discounts
are excluded; supplier-specific EV billing adjustments are not independently
verified. Exceeding 6 kW is not itself a penalty.

Peak-hour classification uses the published household schedule, not estimated
EV bonus slots. Peak costs still use applicable effective rates, including
eligible estimated EV bonuses. The rate cache is limited to its fetched range;
flat-rate and unsupported schedules do not imply peak hours.

### Calendar-day detail

`GET /api/analytics/day?date=YYYY-MM-DD&timezone=Europe/London` accepts optional
`device_id` and `exclude_ev` (default false). It uses the same authentication,
analytical query lane and timeout as the other analytics endpoints. Invalid
dates/timezones, future dates and days before the supported epoch return 422.
The date describes a local calendar day, including 23/25-hour DST days; today
ends at request time. `calendar_to` retains the actual next local midnight.
Daily archives use their recorded calendar timezone, reported explicitly if it
differs from the requested timezone.

One read transaction supplies `grid` and nullable `adjusted` summaries,
the selected-basis `history`, nullable `grid_history` for an EV-excluded chart
reference, `tariff`, original positive-power `charging` periods, `meter_gaps` and
derived `transition_gaps`. Chart gap ranges are not truncated with the event log.
Configuration, telemetry and cached-price reads share the
same SQLite snapshot. `date`, `today`, `timezone`, `from`, `to`, `calendar_to`,
`partial`, `device_id`, `data_version` and `config_revision` identify that snapshot.
`ev_savings_from` gives its configured policy date, not a later configuration read.
`exclude_ev` reports the basis actually returned. When EV analysis is not
configured or raw history has expired, `adjusted` is null,
`ev_unavailable_reason` explains why, and grid analysis remains available rather
than masquerading as non-EV data.

`coverage` gives `meter_seconds`, nullable `ev_seconds`, `joint_seconds` (before
guards), and `adjusted_seconds` (after guards). EV coverage describes the
requested day, separately from tariff eligibility coverage and price coverage.
`peak_overlaps_ev` is true/false only when an original known EV state covers the
selected peak timestamp; otherwise it is null, not an assertion of no charging.
Overlap does not prove that charging caused the whole peak.

`events` includes at most 200 chronological `meter_gap`, `ev_gap`,
`ev_transition` and selected-basis `exceedance` periods, each with `from`, `to`
and nullable `peak_w`. `event_count` exposes truncation. Exceedance episodes
join contiguous supported segments strictly above 6 kW; unsupported time breaks
them. No episode bridges a missing period. Archived events are not reconstructed;
`raw_available` and `warnings` explain their absence.
`recovery_available` indicates whether this active-meter day is eligible for the
existing `POST /api/recovery` action. It never starts polling or recovers Ohme
history, and mutations still enforce their normal revision and eligibility checks.

All metrics are observed-period results, not full-day projections or a bill.
Frontend day links use `#day/YYYY-MM-DD/{demand|ev|coverage}` with meter, calendar
timezone and EV basis in their query string. The pages are fixed snapshots until
manually refreshed; navigation preserves the overview range and scroll position
within the current document.

Each `/api/analytics/daily-peaks` row's `pricing` has the same fields and
availability rules as the summary estimate, calculated independently over that
row's actual calendar-day bounds. It prices both all energy while demand exceeds
6 kW and only the excess beyond 6 kW, not a daily 6 kWh allowance. A missing rate
on one day does not suppress another day's fully priced estimate. Disabled
pricing, inactive meters, missing observations and insufficient retained detail
retain explicit per-row explanations.

`GET /api/analytics/history` additionally accepts `interval=auto|1m|5m|15m|30m|1h|6h|1d` and `max_points` (default 1,500, maximum 4,000). An explicit interval that cannot fit the output bound returns 422, rather than silently changing it.

History returns equal-length columnar arrays: bucket start/end Unix seconds, observed-time mean W, sampled peak W/time, trailing 15-minute W, observed duration, bucket coverage and rolling-window coverage. Missing values are null. Recent buckets are UTC aligned; fixed `1d` chart buckets are distinct from local-calendar daily peaks.

`series.mean_ev_w` and `series.ev_coverage_pct` are aligned to those same buckets
in both grid and EV-excluded responses. EV mean power is duration-weighted over
available recorded Home Assistant intervals, independently of meter coverage;
coverage uses the full bucket duration. Missing EV states, expired raw history,
an unconfigured EV source or a non-active meter produce null means and zero
coverage, not inferred zero consumption. Partial coverage is reported explicitly;
the browser draws EV means only for fully covered buckets.

Expired raw data requires at least five-minute resolution. Daily archives require
`auto`/`1d` and the frozen archive calendar timezone for summaries. Responses expand
endpoints to retained boundaries, report actual `from`/`to`, and include warnings.
Daily chart buckets follow the archive timezone and may be 23/25 hours; inspect
`bucket_alignment` and actual bucket endpoints. Trailing 15-minute demand in daily
archives is null (rolling coverage is zero) and carries an unavailability warning.

`GET /api/storage` accepts optional `device_id` and returns deployment policy,
capacity including WAL/SHM/journals, retention watermarks, recovery progress and up
to 100 unresolved historical windows (timestamps in microseconds). SSE health also
exposes `storage_budget_bytes`, `storage_paused`, maintenance status, recovery
cursor/target/counts, and separate last-attempt/success/store times. Collection
can report `polling_state=storage_paused` and `storage_state=paused`.

The detailed [methodology](analytics-methodology.md) defines integrations, clipping, gaps and rolling evaluation times.

## Errors and limits

Errors use `application/problem+json`, a safe code/detail, status and request ID. Validation errors never echo raw credential inputs.

401 means local session failure; upstream invalid credentials in connectivity tests use 422 so they do not log the dashboard user out. Other relevant statuses are 403 (CSRF/Origin), 409 (revision), 413 (16 KiB request body limit), 422 (invalid settings/range), 429 (rate/stream/login limits), 503 (storage, upstream, analytics busy/rebuilding) and 504 (query deadline).

`Retry-After` accompanies retryable throttling/busy responses. The analytical lane permits one expensive query at a time with a one-second bounded wait and ten-second deadline. Ordinary API data is non-cacheable; hashed static assets are immutable. `GET /healthz` checks worker/process liveness; `GET /readyz` checks storage readiness independently of Kraken connectivity.
