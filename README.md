# Home Energy Monitor

A private Octopus Home Mini electricity dashboard for an x86-64 host running Linux and Docker. One non-root container serves the bundled web UI over HTTPS by default, collects telemetry in the background and stores it in SQLite WAL. An explicit trusted-LAN HTTP mode is available without certificates.

## Features

- Live grid demand and separate collection, freshness, storage and connection indicators over SSE.
- Responsive architectural-grid UI with light mode by default, a dark-mode switch on the sign-in page and dashboard, a browser-saved theme preference and theme-aware charts.
- 5-minute through 30-day shortcuts (including 12 hours), custom history, sampled peaks and an expanded five-day peaks table.
- Reference comparison at 6 kW during scheduled peak hours: observed time above the rating, all energy during those periods, and only the excess energy.
- Optional Octopus household tariff pricing, with separate estimated costs for all energy while above 6 kW and only the excess.
- Optional Intelligent Octopus Go bonus half-hours inferred from Ohme history under an explicit Prioritise Savings assumption.
- Optional Ohme power history from Home Assistant, with a separate EV-excluded analysis view and joint-data coverage.
- Optional read-only FoxESS Cloud battery samples and tariff-based savings, ROI and payback estimates.
- Supplier-reported half-hour grid exports and estimated outgoing tariff value by day.
- Live Ohme plug and charging status, with current and upcoming charging windows when Ohme supplies a plan.
- Settings for API-key replacement, account/meter discovery, connectivity testing and polling control; password-protected by default, with explicit password-free LAN access available.
- Always-on collection, restart-safe gap recovery, bounded storage, 30-day raw / 396-day five-minute / ten-year daily history, and gap/coverage reporting with local-calendar/DST handling.
- Verified AMD64 container builds, hash-locked dependencies and a 140 MiB container memory guardrail.

The peak-hour comparison requires a cached supported Octopus day/night schedule
covering the selected range. Without one, or without sufficient retained detail,
the comparison is unavailable rather than assuming a schedule.

**Measurement limitations:** this is sampled grid import, not necessarily total household demand when solar/batteries supply power. Missing telemetry is unknown, not zero. Results are estimates, not billing reconciliation, an inverter installation design or a G98/G99 compliance decision.

## Grid export

The overview fetches Octopus's supplier-reported export half-hours for today.
Select another date to retrieve earlier readings. The report requires a saved
Octopus account and API key, one unambiguous export meter and a single-register
outgoing tariff. Readings may arrive after the export occurs; missing half-hours
are shown in the coverage count rather than assumed to be zero. Values use
published outgoing rates and are estimates, not confirmed payments. The daily
report is fetched on demand and is separate from inverter power. When battery
savings tracking is configured, a background collector also stores supplier
export intervals from the tracking start date, backfills history and revisits
older intervals for late readings and corrections. The demand and daily charts
use these stored intervals when tracking is active and overlay them on a separate
kWh-per-half-hour scale. Missing slots remain gaps, not zero; windows longer than
31 days and archived meters other than the active meter do not show the overlay.
If the supplier export meter changes, collection reports an error instead of
combining meters. Restarting battery tracking selects the new meter but discards
the previous battery savings archive. Collection also pauses when storage is full.

## FoxESS battery samples

In **Settings > FoxESS battery**, enter the inverter serial number and a FoxESS
Cloud API management key, enable collection and save. The key stays in the private
database and backups; HTTPS is recommended. The app reads the Open API every
five minutes independently of Octopus collection. Other FoxESS applications
share the vendor's daily request allowance.

The overview shows the latest recorded state of charge, charging, discharging and
inverter-reported export power. The overview and daily demand charts overlay
battery charging and discharging on the same watt axis as grid power, with state
of charge on a separate 0–100% axis. They plot stored samples at their recorded
times without filling in missing history. Select a shorter window if more than
5,000 samples are available.
Choose **Recover battery history** to request available FoxESS samples for that
window independently of Octopus meter recovery. The persistent recovery pass
continues after a restart and does not stop live collection. It excludes the
newest three minutes and is limited to the configured raw retention period
(normally 30 days, at most 31 days per request).

Measurements are source-timestamped and may be delayed, missing or unavailable
from FoxESS; completing a recovery pass does not establish complete coverage.
Expired samples are not restored. Inverter export power is not proof of settled
export or payment.

To track battery savings, enable FoxESS, household tariff pricing and Ohme
history, fetch the rates, then enter the installation date, usable capacity,
round-trip efficiency and investment under **Settings > Battery savings**.
The date starts at midnight in Europe/London. Optional opening savings represent
only savings before that date. Restarting tracking replaces the previous archive;
only retained or recoverable history can be recalculated.

The estimate assumes grid-only charging and counts battery energy used by the
house at effective peak rates, less its allocated charging cost. If there is no
solar or other export source, enable **Include all grid export in battery ROI**
to add supplier export value and subtract known allocated export charging costs.
Existing installations leave this option off until enabled. Battery export
costs already discarded by an older archive cannot be recovered; the resulting
ROI is flagged incomplete. Household savings conservatively omit intervals with
EV charging or missing EV/export evidence. Unknown opening energy, gaps and
missing prices can leave savings incomplete; they are not treated as zero-cost
energy. Summaries and the remaining cost inventory persist after raw samples expire. See
[battery savings methodology](docs/analytics-methodology.md#battery-savings-and-payback).

## Run on a Linux host

[GitHub Actions publishes verified `linux/amd64` images to GHCR](docs/registry-deployment.md). Select a successful run's digest and let Portainer download it. Private packages use a read-only package token stored in Portainer; publishing uses GitHub's automatic token. Your Octopus key stays in the host's private database, never in the image or build pipeline.

**Using Portainer?** Both stacks now protect the entire dashboard with a username and password. Use the [certificate-free HTTP guide](docs/portainer-http-installation.md) or [HTTPS guide](docs/portainer-installation.md). Default username: `admin`; passwords are supplied through a private runtime file. HTTP credentials remain unencrypted, so use HTTPS for transport security.

For the default HTTPS deployment with the Compose CLI:

**Storage upgrade requirement:** prepare a dedicated bounded data filesystem before
deploying this version. The shipped stacks refuse unbounded data directories.
Follow [storage management and migration](docs/storage-management.md), including
setting `ENERGY_DATA_DIRECTORY` for Compose.

1. Install Docker Engine and the Compose plugin on **x86-64 Linux**.
2. Follow [deployment](docs/deployment.md) to create an administrator password file and a locally trusted HTTPS certificate. Never put real secrets in Git.
3. Copy `.env.example` to `.env`, set your host's LAN address, certificate paths, trusted hostnames and HTTPS origins.
4. Set the build version from Git and run `docker compose up -d --build`, following the [deployment commands](docs/deployment.md).
5. Open your configured HTTPS address on port 8443, sign in and enter your Octopus API key/account. Test connectivity to discover the electricity meter, select it, then save with polling enabled.

The device ID is the **electricity smart meter EUI-64**, not the Home Mini serial number. Polling defaults to 300 seconds. No port forwarding or external dashboard service is required.

## Back up the database before upgrading

Backups contain your Octopus API key, password hash and session metadata. Keep
them private on separate protected storage, with a finite retention policy.
Do not copy the live SQLite database alone: it uses a WAL.

For the Portainer stacks, stop the collector in Portainer, then run on the Docker host.
Replace `/opt/home-energy` with your configured `ENERGY_ROOT` and use the image
of the stopped container, not the new image. Mount separate protected backup
storage at `/srv/home-energy-backups` first:

```sh
ENERGY_ROOT=/opt/home-energy
IMAGE_ID=$(docker inspect --format '{{.Image}}' home-energy)
sudo install -d -m 700 -o 10001 -g 10001 /srv/home-energy-backups
docker run --rm --network none --user 10001:10001 \
  --memory 140m --memory-swap 140m \
  --mount "type=bind,src=$ENERGY_ROOT/data,dst=/data" \
  --mount type=bind,src=/srv/home-energy-backups,dst=/backup \
  --entrypoint energy-admin "$IMAGE_ID" \
  backup --output "/backup/energy-$(date +%Y%m%d-%H%M%S).sqlite3"
```

Confirm the backup command succeeds before upgrading; it checks the snapshot and
refuses to overwrite a file. Restart the container in Portainer after the backup.
For Compose deployments, use the [Compose backup instructions](docs/operations.md#backup).
Keep the old image and its matching backup for rollback, and see
[restore and upgrade](docs/operations.md#restore-and-upgrade) before restoring.
Collection stops during backup; any gap is recoverable only if Kraken still has it.

## Exploring the graph

**Auto-refresh graph** controls only the displayed analysis. Turn it off to keep
the graph and selected dates stable while live readings and background polling
continue. **Refresh graph** updates the view manually; turning auto-refresh back
on updates it immediately. These controls do not save or change collection settings.

Use the **12 hours** shortcut or the other presets to view the latest window.
The **<** and **>** buttons move backward/forward by exactly the selected window's
duration, including custom ranges. Navigation fixes the dates, so subsequent
automatic updates do not jump back to now. Forward navigation cannot move beyond
the current time; choose a preset to return to a live-following window.
Dragging across the graph selects a custom fixed window and updates **From** and
**To**. Auto-refresh, manual refresh and the EV toggle keep that selected window.

**Exclude EV charging** is a toggle: off shows whole-meter grid import; on uses
joint meter/Home Assistant data. The graph shows sampled peak,
without the observed-mean or trailing fifteen-minute curves. A dashed **6 kW** reference appears
when within the visible power scale. Shading identifies API-defined household
off-peak intervals and, when configured, estimated EV bonus half-hours. Separate
strips identify observed charging and unresolved rates. Expand **EV charging and
bonus-rate periods** for timestamps and prices. These indicators work in both EV
analysis modes and clip to chart zoom; missing periods are not guessed.
Fetch rates in Settings first.

An amber **EV charging (W)** line shows recorded Home Assistant mean power for
the active meter, whether EV exclusion is on or off. It is independent of meter
coverage. Missing or incomplete EV buckets are gaps, not zero; expired EV
history is unavailable. The line appears when the window contains EV readings.

**Daily sampled peaks** is always expanded and shows five calendar days ending
at the viewed window, newest first, independently of the graph's duration.
The latest day may be partial. It uses the configured calendar timezone (or
archive timezone for archived history), the selected meter and the EV toggle.
It also shows each day's estimated cost of only the excess energy above 6 kW,
using dated household tariff rates. Costs cover observed energy only, not gaps;
the latest partial day is not extrapolated. Unavailable days or incomplete
price coverage remain
unavailable rather than showing zero. Enable and fetch tariff pricing in
Settings to see costs.

## Recovering gaps in the graph

Select the active meter and affected time range, then use **Recover missing
readings** below the range controls. Meter polling must already be enabled; the
action never starts it or saves credential drafts. It queues a persistent pass
over the selected raw-history range (up to 31 days, normally 30), preserving any
pending recovery work and excluding the newest three minutes.

The collector skips fully supported leading fifteen-minute windows and requests
the remaining range through the existing Octopus rate governor in requests of at
most six hours, processing the response locally in windows. Recovery requests are
spaced between live polls; oversized responses and some failures use smaller ranges.
Once daily after 00:05 in the configured timezone, it also queues the previous
complete local calendar day for that same rate-governed review.
Watch the recovery status and Collection health; a long range can take many
polling intervals. An animated indicator shows queued/checking/waiting recovery,
along with the cursor, target and last progress time. Paused recovery explains
whether polling, storage or connection settings need attention. Completion is
shown separately from **finished with gaps**, including after a page reload.
Disconnected live updates show that progress is unknown, not that recovery
finished. The animation respects reduced-motion preferences.
Recovered readings update the graph, coverage, energy and
cost estimates. Missing/unavailable upstream data remains a visible gap, never
an interpolated line or fabricated zero. This recovers Octopus meter data, not
missing Home Assistant history, and cannot restore expired raw archives.

## Excluding EV charging with Home Assistant

If the Ohme integration is already configured in Home Assistant:

1. Find its **Power** entity under **Developer tools > States** (for example
   `sensor.ohme_home_pro_power`). The unit must be W or kW. Ensure Recorder includes
   the entity; Home Assistant normally retains detailed history for ten days.
2. Create a long-lived access token under your Home Assistant profile's
   **Security** tab. An administrator token is required when the dashboard needs
   to verify a stale cached timestamp. Treat it as a credential; do not put it in
   Git or screenshots.
3. In this dashboard's **Settings > Ohme via Home Assistant**, enter the Home
   Assistant URL, entity ID and token. Use a URL reachable from the energy
   monitor's container, such as the Home Assistant LAN IP. Container localhost is
   not your Home Assistant host, and `.local` discovery may not work in Docker.
4. Select **Test Home Assistant** to check power and recent history without
   saving. Enable **Collect Ohme power history** and **Save settings**.
5. In the overview, turn on **Exclude EV charging**. The live
   card stays whole-meter grid demand; history, coverage, peaks and inverter
   threshold totals use the selected basis.

Home Assistant collection is independent of Octopus polling and runs every 60
seconds. It reads current freshness and recent history, then gradually backfills
in fifteen-minute chunks. Initial lookback uses `APP_RECOVERY_LOOKBACK_DAYS`
(default one day); persisted recovery resumes after restart, limited to raw
retention. Watch collection health and joint coverage while backfill progresses.
No charging controls or Home Assistant mutations are issued.

To retry a logging gap or request an older retained period, select the dates in
the overview and choose **Recover Ohme history**. This requests Home Assistant
Recorder power history independently of Octopus recovery, without requiring
meter polling. Progress and retries persist across restarts; requests are limited
to raw retention (normally 30 days), at most 31 days, excluding the newest three
minutes. Existing recorded power is preserved when Recorder returns missing or
unavailable history. A finished pass does not guarantee complete coverage:
purged records or periods Home Assistant never recorded cannot be restored.
Increasing the initial lookback does not rewind an existing recovery cursor;
use this action to explicitly retry an older range.

With collection enabled, the overview's **EV charger** card finds the official
Ohme status sensor on the same Home Assistant device as the configured power
sensor. It uses an administrator token to read status and call the read-only
**Ohme: List charge slots** action. If status is unavailable, fresh charger
power can indicate charging, but zero power does not establish whether the EV
is plugged in. Planned windows use the browser's local time and may change or
be unavailable between charging sessions. They are not household tariff slots.

EV exclusion is an estimate based on recorded power changes, not a household
submeter. Missing/unavailable EV history is unknown, not zero. Unreported Home
Assistant outages can leave stale recorded states. Meter and Ohme updates can
arrive at different times, so the minute before and after each recorded charging
start/stop is also unknown. These periods are omitted from adjusted peaks,
energy, threshold totals and costs, with reduced coverage shown rather than
guessed household demand. Original charging evidence still determines bonus
off-peak eligibility. Adjusted analysis is limited
to the selected active meter's retained raw readings (normally 30 days); older
grid-only aggregates cannot be subtracted accurately. Solar/batteries can still
make non-EV grid import lower than actual household load.

The Home Assistant token stays in the backend database and private backups,
never in browser responses. HTTPS is recommended for both connections; HTTP
sends credentials unencrypted. Keep dashboard access restricted and protect
backups.

## Octopus tariff pricing

In **Settings > Tariff pricing**, fetch pricing for your saved Octopus account
and selected electricity meter. Enable cost estimates and save settings to add
both costs to the above-6 kW tile and inverter comparison. Pricing refreshes every
six hours while enabled, independently of meter polling; fetching prices never
starts meter collection.

The app discovers dated import agreements and retrieves published unit rates
including VAT. For supported day/night tariffs, including Intelligent Octopus Go,
it uses the account API's household schedule rather than guessing off-peak times.
Rate changes and UK clock changes are respected. These are household-rate
estimates, excluding standing charges and account-specific discounts, not an
Octopus bill or guaranteed battery savings. Without the optional assumption below,
smart-charging adjustments remain excluded.
Exceeding 6 kW does not itself incur an extra Octopus charge.

Choose **Excluding EV charging** to price supported non-EV grid import using Home
Assistant data. Missing telemetry or EV history is never extrapolated. Missing
applicable rates make costs unavailable, rather than zero or a partial total.
Price coverage refers to observed above-threshold time, separately from telemetry
coverage. The cache covers up to 31 days of raw retention and two days ahead;
older periods may have no applicable prices. Unsupported schedules or
payment-method-specific feeds are reported explicitly, not guessed. See the
[methodology](docs/analytics-methodology.md) for archived-data limitations.

### Ohme bonus off-peak periods

If **all** your charging uses Intelligent Octopus Go **Prioritise Savings**,
enter the date this became true in **Settings > Tariff pricing > Prioritise
Savings start date**, save, then **Fetch Octopus pricing**. For example, enter
`2026-10-01` for 1 October 2026. Leave it blank to keep published-schedule pricing.
The date is interpreted in Europe/London, independently of browser timezone.

From that date, recorded positive Ohme power earns an **estimated off-peak rate
for the entire settlement half-hour**, not just the charging minutes. The rate
uses the dated night price for the matching Intelligent agreement. This changes
the above-6 kW tile, comparison row and daily excess costs consistently, including
when EV demand is excluded. It never changes measured demand or threshold energy.

This is an explicit assumption, not automatic detection of smart versus Max
charging or independent verification of the six-hour allowance. Do not enable it
if you use Max/Boost or Prioritise Target beyond the allowance. Clear the date if
that policy changes. Account/meter or Ohme URL/entity changes through partial API
updates clear it unless explicitly reconfirmed.

Missing EV evidence does not prove a half-hour was charged at the peak rate:
affected daytime costs remain unavailable. A supported charge can establish a
bonus even if other minutes in that half-hour are missing. Historical zero
charging requires complete recorded half-hour coverage. An unfinished/future slot
can still earn a bonus, so it is not guaranteed peak-priced.

Existing power history is reused, including corrections and backfill; no extra
Home Assistant entities, automations or charger controls are required. Stale
Recorder states, standby/preconditioning power and solar/battery behaviour can
affect inference. A home battery supplying only the house does not change earned
rate periods, but the graph still measures grid import, not total household load
or battery savings. Archived data without retained EV evidence cannot establish
new bonus periods. See the [methodology](docs/analytics-methodology.md).

This version upgrades the database to schema 8. Take a consistent private backup
before upgrading; rolling back to an older application requires that backup.

## Daily analysis

Select a date in **Daily sampled peaks** to open that calendar day's detail page.
The links retain the selected meter, calendar timezone and EV analysis basis, and
can be bookmarked or opened in another tab. The page uses the full local day,
not the table's possibly clipped window; today ends at request time. Clock-change
days retain their actual 23/25-hour duration.

**Daily demand** shows supported energy, peaks, the 6 kW comparison, applicable
excess costs, peak-window inspection and a grid/non-EV comparison. **EV & tariff**
separates recorded charging from scheduled and estimated bonus household slots.
**Coverage & events** distinguishes meter gaps, missing Ohme evidence, charging
transition guards and observed exceedance episodes, with an eligible meter-only
recovery action. Missing data and unavailable prices are never represented as
zero. Archived days retain grid metrics at their actual resolution; EV exclusion
and detailed events require raw history.

Daily views are fixed snapshots with manual refresh; live collection continues.
Returning to the overview in the same tab preserves its range and scroll position.
These views describe evidence, not appliance diagnoses, complete-day extrapolations
or guaranteed battery savings.

## Documentation

- [Deployment and HTTPS](docs/deployment.md)
- [Portainer installation and configuration](docs/portainer-installation.md)
- [Username-protected Portainer HTTP deployment](docs/portainer-http-installation.md)
- [Automated image publishing and GHCR deployment](docs/registry-deployment.md)
- [Architecture](docs/architecture.md)
- [API contracts](docs/api.md)
- [Analytics methodology](docs/analytics-methodology.md)
- [Operations, backup and recovery](docs/operations.md)
- [Storage limits, retention and gap recovery](docs/storage-management.md)
- [Validation and outstanding release gates](docs/validation.md)
- [Original detailed implementation plan](docs/implementation-plan.md)

## Development

The sign-in page and dashboard footer display **Build N (revision)**. `N` is the
number of commits reachable from the built revision, so every new commit advances
the number without editing a version file. Rebuilding the same commit keeps its
number; branches can share a number, so the 12-character Git revision identifies
the exact source. Builds from modified local checkouts show **uncommitted changes**.
The number advances when changes are committed, not on each edit or browser refresh.
Frontend builds derive this automatically from full Git history (use
`git fetch --unshallow` for a shallow clone). Published Docker images bake in the
same identity through `APP_BUILD_VERSION`; redeploy the new image to see it in the UI.
This build identifier is separate from the package/API semantic version.

Python 3.12+ and Node 22+ are required. On Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install --require-hashes -r requirements-dev.lock
.\.venv\Scripts\python -m pip install --no-deps --no-build-isolation -e .
Set-Location frontend
npm ci
npm run build
npx playwright install chromium
npm test
Set-Location ..
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python -m mypy backend\app
.\.venv\Scripts\python -m ruff check backend tests
```

On Linux, use `.venv/bin/python` instead. Browser tests start a loopback-only, synthetic HTTP fixture. The installed `energy-monitor` entry point defaults to HTTPS; certificate-free HTTP requires explicit `APP_TRANSPORT=http` and matching HTTP origins. It validates environment settings and starts exactly one uvicorn worker. Do not use uvicorn reload or additional workers: they would create duplicate collectors and independent session caches.

Regenerate Python locks after deliberate dependency changes:

```text
python -m piptools compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url --no-emit-trusted-host --output-file requirements.lock pyproject.toml
python -m piptools compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url --no-emit-trusted-host --extra dev --output-file requirements-dev.lock pyproject.toml
```

Use `npm install` to update the frontend lock after changing its manifest. The runtime contains no Node, browser, test runner, ORM, pandas, Redis or external CSS/JS CDN dependency.

The frontend build retains uPlot's license at `/assets/uplot-LICENSE.txt`. Installed Python wheels retain their distribution license metadata in the image.
