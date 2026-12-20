import { test, expect } from "@playwright/test";
import { execFileSync } from "node:child_process";

test("overview panels use compact desktop and stacked mobile layouts", async ({ page }) => {
  await page.route("**/api/config", async route => {
    const response = await route.fetch();
    const config = await response.json();
    config.foxess_enabled = true;
    await route.fulfill({ response, json: config });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("http://127.0.0.1:8767/");
  await expect(page.locator("#battery-status")).toBeVisible();
  await expect(page.locator("#ev-status")).toBeVisible();
  const capacity = (await page.locator(".capacity-block").boundingBox())!;
  const metrics = (await page.locator(".metrics").boundingBox())!;
  const battery = (await page.locator("#battery-status").boundingBox())!;
  const ev = (await page.locator("#ev-status").boundingBox())!;
  const health = (await page.getByRole("region", { name: "Collection health" }).boundingBox())!;
  expect(metrics.y - (capacity.y + capacity.height)).toBeLessThanOrEqual(20);
  expect(ev.y).toBeGreaterThanOrEqual(metrics.y + metrics.height);
  expect(ev.y).toBeGreaterThanOrEqual(battery.y + battery.height);
  expect(health.y).toBe(ev.y);
  expect(health.x).toBeGreaterThanOrEqual(ev.x + ev.width);

  await page.setViewportSize({ width: 375, height: 812 });
  const mobileEv = (await page.locator("#ev-status").boundingBox())!;
  const mobileHealth = (await page.getByRole("region", { name: "Collection health" }).boundingBox())!;
  expect(mobileHealth.y).toBeGreaterThanOrEqual(mobileEv.y + mobileEv.height);
  expect(mobileHealth.x + mobileHealth.width).toBeLessThanOrEqual(375);
});

test("live demand readings share emphasis and stack on narrow screens", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("http://127.0.0.1:8766/");
  await expect(page.locator("#demand")).toHaveText("4");
  await expect(page.locator("#hero-direction")).toHaveText("Import");
  await expect(page.locator("#hero-headroom")).toHaveText("2 kW");
  await expect(page.locator("#hero-load-pct")).toHaveText("66.7% of Ref");
  const metrics = page.locator(".hero-metric");
  await expect(metrics).toHaveCount(3);
  const sizes = await page.locator(".hero-value").evaluateAll(values =>
    values.map(value => getComputedStyle(value).fontSize));
  expect(new Set(sizes).size).toBe(1);
  const desktop = await Promise.all((await metrics.all()).map(metric => metric.boundingBox()));
  expect(desktop[0]!.y).toBe(desktop[1]!.y);
  expect(desktop[1]!.y).toBe(desktop[2]!.y);
  expect(desktop[0]!.x).toBeLessThan(desktop[1]!.x);
  expect(desktop[1]!.x).toBeLessThan(desktop[2]!.x);

  await page.setViewportSize({ width: 375, height: 812 });
  const mobile = await Promise.all((await metrics.all()).map(metric => metric.boundingBox()));
  expect(mobile[0]!.y + mobile[0]!.height).toBeLessThanOrEqual(mobile[1]!.y);
  expect(mobile[1]!.y + mobile[1]!.height).toBeLessThanOrEqual(mobile[2]!.y);
  for (const bounds of mobile) {
    expect(bounds!.x).toBeGreaterThanOrEqual(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(375);
  }
});

test("live net demand ignores readings within the 40 W deadband", async ({ page }) => {
  const readings = [40, -40, 41, -41];
  let readingIndex = 0;
  await page.route("**/api/telemetry/live", route => {
    const snapshot = {
      device_id: "AA-BB-CC-DD-EE-FF-00-11",
      data_version: 1,
      reading: { read_at: new Date().toISOString(), demand_w: readings[readingIndex], import_demand_w: null },
      health: {
        polling_state: "disabled", telemetry_state: "fresh", storage_state: "ok", error_code: null,
        last_success_at: null, next_attempt_at: null, last_attempt_at: null, last_stored_at: null,
        recovery_incomplete: false, low_disk: false, database_bytes: null, disk_free_bytes: null,
        storage_budget_bytes: 0, storage_paused: false, maintenance_error: null, last_maintenance_at: null,
        recovery_state: "idle", recovery_active: false, recovery_pending: false,
        recovery_cursor_at: null, recovery_target_at: null, recovery_gap_count: 0,
        recovery_last_progress_at: null, recovery_error: null,
      },
    };
    return route.fulfill({
      status: 200,
      contentType: "text/event-stream",
      body: `event: snapshot\ndata: ${JSON.stringify(snapshot)}\n\n`,
    });
  });

  await page.goto("http://127.0.0.1:8766/");
  for (const [index, expected] of ["0", "0", "41", "-41"].entries()) {
    readingIndex = index;
    if (index > 0) await page.reload();
    await expect(page.locator("#demand")).toHaveText(expected);
  }
});

test("login, real SSE, charts, configuration and logout", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto("/");
  const count = execFileSync("git", ["rev-list", "--count", "HEAD"], { encoding: "utf8" }).trim();
  const revision = execFileSync("git", ["rev-parse", "--short=12", "HEAD"], { encoding: "utf8" }).trim();
  const version = page.getByLabel("Application version", { exact: true });
  await expect(version).toHaveText(new RegExp(`^Build ${count} \\(${revision}(?:, uncommitted changes)?\\)$`));
  const displayedVersion = await version.textContent();
  await expect(page.getByText("HTTP connection:", { exact: false })).toBeVisible();
  await expect(page.getByLabel("Username", { exact: true })).toHaveValue("admin");
  await page.getByLabel("Dashboard password").fill("fixture-only-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("#stream-health")).toHaveText("Dashboard connected");
  await expect(version).toHaveText(displayedVersion!);
  await expect(page.locator(".transport-warning")).toHaveCount(0);
  await expect(page.getByText("HTTP connection:", { exact: false })).toHaveCount(0);
  await expect(page.locator("#demand")).toHaveText("4");
  await expect(page.locator("#thresholds tr")).toHaveCount(1);
  await expect(page.locator("#thresholds tr").first()).toContainText("6 kW");
  await expect(page.locator("#chart canvas").first()).toBeVisible();
  await expect(page.locator("#peak")).toHaveText("4 kW");
  await expect(page.locator("#above-6kw-time")).toHaveText("Unavailable");
  await expect(page.locator("#above-6kw-energy")).toHaveText("Unavailable");
  await expect(page.locator("#above-6kw-excess")).toHaveText("Unavailable");
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(version).toBeVisible();
  await expect(page.locator("#key-status")).toContainText("API key saved");
  expect(await page.content()).not.toContain("fixture-only-key");
  await page.getByLabel("Polling interval (seconds)").fill("60");
  await page.getByRole("button", { name: "Save settings" }).click();
  await expect(page.locator("#test-result")).toHaveText("Settings saved.");
  await expect(page.getByLabel("Polling interval (seconds)")).toHaveValue("60");
  await page.getByRole("link", { name: "Overview", exact: true }).click();
  await page.getByRole("button", { name: "7 days", exact: true }).click();
  await expect(page.getByRole("button", { name: "7 days", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "24 hours", exact: true })).toHaveAttribute("aria-pressed", "false");
  await expect(page.locator("#analysis-status")).toContainText("Chart buckets: 15 min");
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByLabel("Dashboard password")).toBeVisible();
  await expect(version).toHaveText(displayedVersion!);
  expect(errors).toEqual([]);
});

test("protected endpoints, origin checks and missing data presentation", async ({ page }) => {
  const response = await page.request.get("/api/config");
  expect(response.status()).toBe(401);
  const denied = await page.request.post("/api/auth/login", { data: { username: "admin", password: "fixture-only-password" } });
  expect(denied.status()).toBe(403);
  await page.goto("/");
  await page.getByLabel("Dashboard password").fill("fixture-only-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("#thresholds tr")).toHaveCount(1);
  await page.locator("#from").fill("2025-01-01T00:00");
  await page.locator("#to").fill("2025-01-02T00:00");
  await page.getByRole("button", { name: "Apply custom range" }).click();
  await expect(page.locator('[data-minutes][aria-pressed="true"]')).toHaveCount(0);
  await expect(page.locator("#coverage")).toHaveText("0%");
  await expect(page.locator("#energy")).toContainText("Unavailable");
  await expect(page.locator("#above-6kw-time")).toHaveText("Unavailable");
  await expect(page.locator("#above-6kw-energy")).toHaveText("Unavailable");
  await expect(page.locator("#above-6kw-excess")).toHaveText("Unavailable");
});

test("6 kW tile uses summary totals and updates with the selected window", async ({ page }) => {
  let seconds = 3661.25;
  let energy = 8.125;
  let excess = 2.023;
  await page.route("**/api/analytics/summary?**", async route => {
    const response = await route.fetch();
    const summary = await response.json();
    summary.observed_seconds = 100000;
    const threshold = summary.peak_thresholds.find((value: { threshold_w: number }) => value.threshold_w === 6000);
    threshold.seconds_above = seconds;
    threshold.energy_when_above_kwh = energy;
    threshold.excess_energy_kwh = excess;
    await route.fulfill({ response, json: summary });
  });
  await page.goto("http://127.0.0.1:8766/");
  await expect(page.locator("#above-6kw-time")).toHaveText("1 h 1 min 1.25 s");
  await expect(page.locator("#above-6kw-energy")).toHaveText("8.125 kWh");
  await expect(page.locator("#above-6kw-excess")).toHaveText("2.023 kWh");
  seconds = 90061;
  energy = 200;
  excess = 50;
  await page.getByRole("button", { name: "7 days", exact: true }).click();
  await expect(page.locator("#above-6kw-time")).toHaveText("25 h 1 min 1 s");
  await expect(page.locator("#above-6kw-energy")).toHaveText("200 kWh");
  await expect(page.locator("#above-6kw-excess")).toHaveText("50 kWh");
  seconds = 60;
  energy = 0.125;
  excess = 0.025;
  await page.locator("#from").fill("2026-01-01T00:00");
  await page.locator("#to").fill("2026-01-02T00:00");
  await page.getByRole("button", { name: "Apply custom range" }).click();
  await expect(page.locator("#above-6kw-time")).toHaveText("1 min");
  await expect(page.locator("#above-6kw-energy")).toHaveText("0.125 kWh");
  await expect(page.locator("#above-6kw-excess")).toHaveText("0.025 kWh");
  await page.setViewportSize({ width: 375, height: 812 });
  await expect(page.locator(".threshold-card")).toBeVisible();
  const bounds = await page.locator(".threshold-card").boundingBox();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(375);
});

test("live polling controls persist and synchronize without saving credential drafts", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Dashboard password").fill("fixture-only-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(page.getByRole("button", { name: "Start polling", exact: true })).toBeEnabled();
  await expect(page.locator("#polling-status")).toContainText("Polling disabled");
  await page.getByLabel("Polling interval (seconds)").fill("75");
  await page.getByRole("button", { name: "Save settings", exact: true }).click();
  await expect(page.locator("#test-result")).toHaveText("Settings saved.");
  await expect(page.getByLabel("Polling interval (seconds)", { exact: true })).toHaveValue("75");
  await expect(page.getByRole("button", { name: "Start polling", exact: true })).toBeEnabled();
  let saved = await (await page.request.get("/api/config")).json();
  expect(saved.thresholds_w).toEqual([6000]);
  expect(saved.poll_interval_seconds).toBe(75);
  expect(saved.polling_enabled).toBe(false);
  expect(saved.account_number).toBe("A-FIXTURE");

  await page.getByLabel("Replace Octopus API key").fill("unsaved-fixture-key");
  await page.getByLabel("Octopus account number").fill("A-UNSAVED");
  await page.getByRole("button", { name: "Start polling", exact: true }).click();
  await expect(page.getByRole("button", { name: "Stop polling", exact: true })).toBeEnabled();
  await expect(page.getByLabel("Enable polling", { exact: true })).toBeChecked();
  await expect(page.locator("#polling-status")).toContainText("Scheduled interval: 75 seconds");
  await expect(page.getByLabel("Replace Octopus API key")).toHaveValue("unsaved-fixture-key");
  await expect(page.getByLabel("Octopus account number")).toHaveValue("A-UNSAVED");
  saved = await (await page.request.get("/api/config")).json();
  expect(saved.polling_enabled).toBe(true);
  expect(saved.account_number).toBe("A-FIXTURE");

  await page.reload();
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(page.getByRole("button", { name: "Stop polling", exact: true })).toBeEnabled();
  await expect(page.getByLabel("Polling interval (seconds)")).toHaveValue("75");
  for (const interval of ["30", "3600", "75"]) {
    await page.getByLabel("Polling interval (seconds)").fill(interval);
    await page.getByRole("button", { name: "Save settings", exact: true }).click();
    await expect.poll(async () => (await (await page.request.get("/api/config")).json()).poll_interval_seconds).toBe(Number(interval));
    await expect(page.locator("#polling-status")).toContainText(`Scheduled interval: ${interval} seconds`);
    await expect(page.getByLabel("Polling interval (seconds)", { exact: true })).toHaveValue(interval);
  }
  const writes: string[] = [];
  page.on("request", request => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/config") writes.push(request.url());
  });
  for (const invalid of ["29", "3601", "45.5", ""]) {
    await page.getByLabel("Polling interval (seconds)").fill(invalid);
    await page.getByRole("button", { name: "Save settings", exact: true }).click();
    await expect(page.locator("#interval:invalid")).toHaveCount(1);
  }
  expect(writes).toHaveLength(0);
  await page.getByRole("button", { name: "Stop polling", exact: true }).click();
  await expect(page.getByRole("button", { name: "Start polling", exact: true })).toBeEnabled();
  await expect(page.getByLabel("Enable polling", { exact: true })).not.toBeChecked();
  saved = await (await page.request.get("/api/config")).json();
  expect(saved.polling_enabled).toBe(false);
  expect(saved.poll_interval_seconds).toBe(75);
});

test("polling errors leave the saved state unchanged and controls usable", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Dashboard password").fill("fixture-only-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(page.getByRole("button", { name: "Start polling", exact: true })).toBeEnabled();
  await page.route("**/api/config", async route => {
    if (route.request().method() === "POST") {
      await route.fulfill({ status: 503, json: { detail: "Synthetic configuration failure" } });
    } else {
      await route.continue();
    }
  });
  await page.getByRole("button", { name: "Start polling", exact: true }).click();
  await expect(page.locator("#message")).toHaveText("Synthetic configuration failure");
  await expect(page.getByRole("button", { name: "Start polling", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Save settings", exact: true })).toBeEnabled();
  await expect(page.getByLabel("Enable polling", { exact: true })).not.toBeChecked();
});

test("short chart presets request exact windows ending now", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Dashboard password").fill("fixture-only-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("#thresholds tr")).toHaveCount(1);
  for (const [label, minutes] of [["12 hours", 720], ["1 hour", 60], ["30 min", 30], ["15 min", 15], ["5 min", 5]] as const) {
    const response = page.waitForResponse(value => {
      const url = new URL(value.url());
      if (url.pathname !== "/api/analytics/history") return false;
      return new Date(url.searchParams.get("to")!).getTime() - new Date(url.searchParams.get("from")!).getTime() === minutes * 60000;
    });
    const before = Date.now();
    await page.getByRole("button", { name: label, exact: true }).click();
    const history = await response;
    expect(history.ok()).toBe(true);
    const url = new URL(history.url());
    const end = new Date(url.searchParams.get("to")!).getTime();
    expect(end).toBeGreaterThanOrEqual(before - 1000);
    expect(end).toBeLessThanOrEqual(Date.now());
    expect((await history.json()).interval_seconds).toBe(60);
    await expect(page.locator("#analysis-status")).toContainText("Chart buckets: 1 min");
    await expect(page.locator("#chart canvas").first()).toBeVisible();
  }
});
