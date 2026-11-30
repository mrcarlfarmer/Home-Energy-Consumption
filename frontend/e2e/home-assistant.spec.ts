import { expect, test } from "@playwright/test";

test.use({ baseURL: "http://127.0.0.1:8767" });

test("Home Assistant settings and real EV-excluded analytics remain separate from grid import", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto("/");
  await expect(page.locator("#peak")).toHaveText("8 kW");
  await expect(page.locator("#energy")).toHaveText("16 kWh");
  await expect(page.locator("#above-6kw-time")).toHaveText("2 h");
  await expect(page.locator("#home-assistant-health")).toContainText("running");
  const charger = page.getByRole("region", { name: "EV charger" });
  await expect(charger.locator("#ev-plug")).toHaveText("Plugged in");
  await expect(charger.locator("#ev-charging")).toHaveText("Not charging");
  await expect(charger.getByRole("listitem")).toHaveCount(1);
  await expect(charger.locator("#ev-plan-note")).toContainText("Ohme plan");

  const adjustedHistory = page.waitForResponse(response =>
    response.url().includes("/api/analytics/history?") && response.url().includes("exclude_ev=true"),
  );
  await page.getByRole("switch", { name: "Exclude EV charging", exact: true }).check();
  await expect(page.locator("#energy-label")).toHaveText("Estimated non-EV import");
  await expect(page.locator("#energy")).toHaveText("5.35 kWh");
  await expect(page.locator("#above-6kw-time")).toHaveText("29 min");
  await expect(page.locator("#above-6kw-energy")).toHaveText("3.867 kWh");
  await expect(page.locator("#above-6kw-excess")).toHaveText("0.967 kWh");
  await expect(page.locator("#coverage")).toHaveText("8.19%");
  await expect(page.locator("#coverage-hint")).toHaveText("Joint meter / Ohme, minus transition gaps");
  await expect(page.locator("#analysis-basis-note")).toContainText("minute before and after recorded charging starts/stops is unknown");
  const history = await (await adjustedHistory).json();
  expect(history.warnings.some((warning: string) => warning.includes("60 seconds before and after"))).toBe(true);
  expect(history.series.observed_seconds.reduce((total: number, seconds: number) => total + seconds, 0)).toBe(7080);
  const peaks: (number | null)[] = history.series.sampled_peak_w;
  expect(peaks.some((peak, index) => peak === null &&
    peaks.slice(0, index).includes(1000) && peaks.slice(index + 1).includes(8000))).toBe(true);
  await expect(page.locator("#above-6kw-hint")).toContainText("excluding EV");
  await expect(page.locator("#days-label")).toHaveText("Daily derived non-EV peaks");
  await expect(page.locator("#thresholds tr").last()).toContainText("3.867 kWh");
  await expect(page.locator("#thresholds tr")).toHaveCount(1);
  await expect(page.locator("#thresholds tr").first()).toContainText("6 kW");
  await expect(page.locator("#chart canvas").first()).toBeVisible();

  await page.getByRole("switch", { name: "Exclude EV charging", exact: true }).uncheck();
  await expect(page.locator("#energy")).toHaveText("16 kWh");
  await expect(page.locator("#above-6kw-time")).toHaveText("2 h");
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(page.getByLabel("Home Assistant URL", { exact: true })).toHaveValue("http://homeassistant.fixture:8123");
  await expect(page.getByLabel("Ohme power entity", { exact: true })).toHaveValue("sensor.ohme_home_pro_power");
  await expect(page.locator("#ha-token-status")).toContainText("Token saved");
  expect(await page.content()).not.toContain("fixture-home-assistant-token");
  const before = await (await page.request.get("/api/config")).json();
  await page.getByRole("button", { name: "Test Home Assistant", exact: true }).click();
  await expect(page.locator("#ha-test-result")).toContainText("Connected. Power: 0 W");
  await expect(page.locator("#ha-test-result")).toContainText("Recent history: available");
  const after = await (await page.request.get("/api/config")).json();
  expect(after.revision).toBe(before.revision);
  expect(JSON.stringify(after)).not.toContain("fixture-home-assistant-token");
  await page.getByRole("button", { name: "Save settings", exact: true }).click();
  await expect(page.locator("#test-result")).toHaveText("Settings saved.");
  expect((await (await page.request.get("/api/config")).json()).has_home_assistant_token).toBe(true);

  await page.getByRole("link", { name: "Overview", exact: true }).click();
  await page.getByRole("switch", { name: "Exclude EV charging", exact: true }).check();
  await expect(page.locator("#above-6kw-time")).toHaveText("29 min");
  await page.route("**/api/analytics/summary?**", async route => {
    await route.fulfill({ status: 503, json: { detail: "Synthetic analysis failure" } });
  });
  await page.getByRole("button", { name: "7 days", exact: true }).click();
  await expect(page.locator("#message")).toHaveText("Synthetic analysis failure");
  await expect(page.locator("#above-6kw-time")).toHaveText("--");
  await expect(page.locator("#thresholds tr")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("Home Assistant freshness permission failures explain how to recover", async ({ page }) => {
  const snapshot = {
    device_id: null,
    data_version: 1,
    reading: null,
    health: { polling_state: "disabled", telemetry_state: "missing", storage_state: "ok" },
    home_assistant: {
      state: "backoff",
      power_w: null,
      reported_at: null,
      error_code: "home_assistant_freshness_access_denied",
      recovery_cursor_at: null,
    },
  };
  await page.route("**/api/telemetry/live", route => route.fulfill({
    status: 200,
    contentType: "text/event-stream",
    body: `event: snapshot\ndata: ${JSON.stringify(snapshot)}\n\n`,
  }));
  await page.goto("/");
  await expect(page.locator("#home-assistant-health")).toContainText(
    "verify the Home Assistant token and administrator access, then save settings",
  );
});

test("Ohme recovery uses the selected window and reports incomplete history", async ({ page }) => {
  const config = await (await page.request.get("/api/config")).json();
  type Recovery = {
    state: "pending" | "complete"; from: string; cursor: string; to: string;
    incomplete_windows: number; expired: boolean; error_code: null;
    retry_at: null; worker_error: null;
  };
  let recovery: Recovery | null = null;
  let requested: { from: string; to: string; expected_revision: number } | undefined;
  let meterRequests = 0;
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {
    if (new URL(request.url()).pathname === "/api/recovery" && request.method() === "POST") meterRequests++;
  });
  await page.route("**/api/home-assistant/recovery", async route => {
    if (route.request().method() === "POST") {
      requested = route.request().postDataJSON();
      recovery = {
        state: "pending", from: requested!.from, cursor: requested!.from, to: requested!.to,
        incomplete_windows: 0, expired: false, error_code: null, retry_at: null, worker_error: null,
      };
      await route.fulfill({ status: 202, json: recovery });
    } else {
      await route.fulfill({ json: { enabled: true, config_revision: config.revision, recovery } });
    }
  });
  await page.goto("/");
  await expect(page.getByRole("button", { name: "Recover Ohme history", exact: true })).toBeEnabled();
  const end = new Date(Date.now() - 2 * 86400000), start = new Date(end.getTime() - 3600000);
  const local = (date: Date) => new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
  await page.locator("#from").fill(local(start));
  await page.locator("#to").fill(local(end));
  await page.getByRole("button", { name: "Apply custom range" }).click();
  await expect(page.getByRole("button", { name: "Recover Ohme history", exact: true })).toBeEnabled();
  const from = await page.locator("#from").inputValue(), to = await page.locator("#to").inputValue();
  await page.getByRole("button", { name: "Recover Ohme history", exact: true }).click();
  await expect(page.locator("#ev-recovery-status")).toContainText("queued or running");
  expect(requested).toEqual({
    from: new Date(from).toISOString(), to: new Date(to).toISOString(), expected_revision: config.revision,
  });
  await expect(page.getByRole("button", { name: "Recover Ohme history", exact: true })).toBeDisabled();
  recovery = { ...recovery!, state: "complete", cursor: recovery!.to, incomplete_windows: 1 };
  await expect(page.locator("#ev-recovery-status")).toContainText("Missing Home Assistant records remain gaps", { timeout: 10000 });
  await expect(page.locator("#ev-recovery-status")).toContainText("1 windows returned incomplete history");
  await expect(page.getByRole("button", { name: "Recover Ohme history", exact: true })).toBeEnabled();
  expect(meterRequests).toBe(0);
  expect(errors).toEqual([]);
});

for (const source of ["polling", "settings"] as const) {
  test(`Ohme recovery waits for the current status after a ${source} save`, async ({ page }) => {
    const config = await (await page.request.get("/api/config")).json();
    const saved = { ...config, revision: config.revision + 1 };
    let releaseOld!: () => void, releaseNew!: () => void;
    const oldResponse = new Promise<void>(resolve => { releaseOld = resolve; });
    const newResponse = new Promise<void>(resolve => { releaseNew = resolve; });
    let requests = 0;
    await page.route("**/api/home-assistant/recovery", async route => {
      const request = ++requests;
      if (request === 1) await oldResponse;
      else await newResponse;
      await route.fulfill({ json: { enabled: true, config_revision: request === 1 ? config.revision : saved.revision, recovery: null } });
    });
    await page.route("**/api/config", async route => {
      if (route.request().method() === "POST") await route.fulfill({ json: saved });
      else await route.continue();
    });
    await page.goto("/");
    await expect.poll(() => requests).toBe(1);
    const button = page.locator("#recover-ohme");
    await expect(button).toBeDisabled();
    if (source === "polling") {
      await page.getByRole("link", { name: "Settings", exact: true }).click();
      await page.getByRole("button", { name: "Start polling" }).click();
    } else {
      await page.getByRole("link", { name: "Settings", exact: true }).click();
      await page.getByRole("button", { name: "Save settings", exact: true }).click();
      await expect(page.locator("#test-result")).toHaveText("Settings saved.");
    }
    await expect.poll(() => requests).toBe(2);
    const oldDone = page.waitForResponse(response => response.url().endsWith("/api/home-assistant/recovery"));
    releaseOld();
    await oldDone;
    await expect(button).toBeDisabled();
    await expect(page.locator("#ev-recovery-status")).not.toContainText("Settings changed");
    releaseNew();
    await expect(button).toBeEnabled();
  });
}

test("Ohme recovery refetches when status observes a polling save before its response", async ({ page }) => {
  const config = await (await page.request.get("/api/config")).json();
  const saved = { ...config, revision: config.revision + 1 };
  let releaseStatus!: () => void, releaseSave!: () => void, postStarted = false, requests = 0;
  const statusResponse = new Promise<void>(resolve => { releaseStatus = resolve; });
  const saveResponse = new Promise<void>(resolve => { releaseSave = resolve; });
  await page.route("**/api/config", async route => {
    if (route.request().method() === "POST") {
      postStarted = true;
      await saveResponse;
      await route.fulfill({ json: saved });
    } else await route.continue();
  });
  await page.route("**/api/home-assistant/recovery", async route => {
    if (++requests === 1) await statusResponse;
    await route.fulfill({ json: { enabled: true, config_revision: saved.revision, recovery: null } });
  });
  await page.goto("/");
  await expect.poll(() => requests).toBe(1);
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Start polling" }).click();
  await expect.poll(() => postStarted).toBe(true);
  releaseStatus();
  await expect(page.locator("#ev-recovery-status")).toContainText("Settings changed in another session");
  releaseSave();
  await expect.poll(() => requests).toBe(2);
  await expect(page.locator("#recover-ohme")).toBeEnabled();
  await expect(page.locator("#ev-recovery-status")).toBeEmpty();
});

for (const status of [202, 409]) {
  test(`stale Ohme recovery request response ${status} cannot replace current status`, async ({ page }) => {
    const config = await (await page.request.get("/api/config")).json();
    const saved = { ...config, revision: config.revision + 1 };
    let revision = config.revision, releasePost!: () => void, postStarted = false;
    const postResponse = new Promise<void>(resolve => { releasePost = resolve; });
    await page.route("**/api/config", async route => {
      if (route.request().method() === "POST") {
        revision = saved.revision;
        await route.fulfill({ json: saved });
      } else await route.continue();
    });
    await page.route("**/api/home-assistant/recovery", async route => {
      if (route.request().method() === "POST") {
        postStarted = true;
        await postResponse;
        const at = new Date(Date.now() - 86400000).toISOString();
        await route.fulfill({ status, json: status === 202 ? {
          state: "pending", from: at, cursor: at, to: at, incomplete_windows: 0,
          expired: false, error_code: null, retry_at: null, worker_error: null,
        } : { detail: "Obsolete request" } });
      } else await route.fulfill({ json: { enabled: true, config_revision: revision, recovery: null } });
    });
    await page.goto("/");
    const button = page.locator("#recover-ohme");
    await expect(button).toBeEnabled();
    await button.click();
    await expect.poll(() => postStarted).toBe(true);
    await page.getByRole("link", { name: "Settings", exact: true }).click();
    await page.getByRole("button", { name: "Start polling" }).click();
    await expect(button).toBeEnabled();
    const oldDone = page.waitForResponse(response =>
      response.url().endsWith("/api/home-assistant/recovery") && response.request().method() === "POST",
    );
    releasePost();
    await oldDone;
    await expect(button).toBeEnabled();
    await expect(page.locator("#ev-recovery-status")).toBeEmpty();
  });
}

test("Ohme recovery clears the previous meter status when a snapshot replaces configuration", async ({ page }) => {
  const config = await (await page.request.get("/api/config")).json();
  const saved = { ...config, revision: config.revision + 1, active_device_id: "new-meter" };
  let replacement = false, requests = 0, releaseNew!: () => void;
  const newResponse = new Promise<void>(resolve => { releaseNew = resolve; });
  await page.addInitScript(() => {
    class TestEventSource extends EventTarget {
      constructor() {
        super();
        window.addEventListener("test-snapshot", event => {
          this.dispatchEvent(new MessageEvent("snapshot", { data: (event as CustomEvent).detail }));
        });
      }
      close() {}
    }
    Object.defineProperty(window, "EventSource", { value: TestEventSource });
  });
  await page.route("**/api/config", async route => {
    if (replacement && route.request().method() === "GET") await route.fulfill({ json: saved });
    else await route.continue();
  });
  await page.route("**/api/home-assistant/recovery", async route => {
    requests++;
    const newConfig = replacement;
    if (newConfig) await newResponse;
    const at = new Date(Date.now() - 86400000).toISOString();
    await route.fulfill({ json: {
      enabled: true, config_revision: newConfig ? saved.revision : config.revision,
      recovery: {
        state: newConfig ? "complete" : "pending", from: at, cursor: at, to: at,
        incomplete_windows: newConfig ? 2 : 7, expired: false, error_code: null,
        retry_at: null, worker_error: null,
      },
    } });
  });
  await page.goto("/");
  await expect(page.locator("#ev-recovery-status")).toContainText("7 windows returned incomplete history");
  await page.locator("#graph-auto-refresh").uncheck();
  const end = new Date(Date.now() - 2 * 86400000), start = new Date(end.getTime() - 3600000);
  const local = (date: Date) => new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
  await page.locator("#from").fill(local(start));
  await page.locator("#to").fill(local(end));
  await page.getByRole("button", { name: "Apply custom range" }).click();
  await expect(page.locator("#window-mode")).toHaveText("Fixed window");
  await expect(page.locator("#ev-recovery-status")).toContainText("7 windows returned incomplete history");
  const previousRequests = requests;
  replacement = true;
  await page.evaluate(() => {
    const snapshot = {
      device_id: "new-meter", data_version: 1, reading: null,
      health: { polling_state: "disabled", telemetry_state: "missing", storage_state: "ok" },
      home_assistant: null,
    };
    window.dispatchEvent(new CustomEvent("test-snapshot", { detail: JSON.stringify(snapshot) }));
  });
  await expect.poll(() => requests).toBeGreaterThan(previousRequests);
  await expect(page.locator("#ev-recovery-status")).toBeEmpty();
  await expect(page.getByRole("button", { name: "Recover Ohme history", exact: true })).toBeDisabled();
  releaseNew();
  await expect(page.locator("#ev-recovery-status")).toContainText("2 windows returned incomplete history");
});
