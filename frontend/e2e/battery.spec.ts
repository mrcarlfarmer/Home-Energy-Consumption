import { expect, test } from "@playwright/test";

test.use({ baseURL: "http://127.0.0.1:8766" });

test("battery savings aligns with FoxESS settings across screen sizes", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  for (const width of [1440, 375]) {
    await page.setViewportSize({ width, height: 900 });
    const serial = (await page.locator("#foxess-serial").boundingBox())!;
    const investment = (await page.locator("#battery-investment").boundingBox())!;
    const key = (await page.locator("#foxess-key").boundingBox())!;
    const opening = (await page.locator("#battery-opening").boundingBox())!;
    expect(investment.x).toBe(serial.x);
    expect(investment.width).toBe(serial.width);
    expect(opening.x).toBe(key.x);
    expect(opening.width).toBe(key.width);
    expect(opening.x + opening.width).toBeLessThanOrEqual(width);
  }
});

test("battery savings settings and estimated payback", async ({ page }) => {
  const auth = await (await page.request.get("/api/auth/session")).json();
  const config = await (await page.request.get("/api/config")).json();
  const configured = await page.request.post("/api/config", {
    headers: { Origin: "http://127.0.0.1:8766", "X-CSRF-Token": auth.csrf_token },
    data: { expected_revision: config.revision, foxess_serial: "SAVINGS-TEST",
      foxess_api_key: "test-key", foxess_enabled: true },
  });
  expect(configured.ok()).toBeTruthy();
  let saved: unknown;
  await page.route("**/api/battery/savings", async route => {
    if (route.request().method() === "POST") saved = route.request().postDataJSON();
    await route.fulfill({ json: saved ? {
      configured: true, available: true, from: "2026-01-01T00:00:00Z", to: "2026-01-02T00:00:00Z",
      investment_gbp: 1000, opening_gbp: 100, charge_kwh: 10, discharge_kwh: 9,
      charge_cost_gbp: 1, avoided_cost_gbp: 4, tracked_savings_gbp: 3, total_savings_gbp: 103,
      export_kwh: 12.345, export_value_gbp: 2.5, export_charge_cost_gbp: 1,
      export_available_slots: 45, export_priced_slots: 44, export_expected_slots: 48,
      export_incomplete: true, export_error: null, export_last_success: null, include_export: true,
      roi_pct: -89.7, remaining_gbp: 897, payback_days: 299, breakeven_at: "2026-10-28T00:00:00Z",
      coverage_pct: 97.3, price_coverage_pct: 90.6, attribution_incomplete: true,
      forecast_note: "Payback projects tracked savings per elapsed day without filling data gaps.",
      start_date: "2026-01-01", capacity_kwh: 20, efficiency_pct: 90,
    } : { configured: false } });
  });
  await page.goto("/");
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await page.getByLabel("Battery investment (£)").fill("1000");
  await page.getByLabel("Opening savings (£)").fill("100");
  await page.getByLabel("Battery installation date").fill("2026-01-01");
  await page.getByLabel("Usable battery capacity (kWh)").fill("20");
  await page.getByLabel("Round-trip efficiency (%)").fill("90");
  await page.getByLabel("Include all grid export in battery ROI").check();
  await page.getByRole("button", { name: "Save battery savings" }).click();
  await expect(page.locator("#battery-savings-settings-status")).toContainText("Tracking starts");
  expect(saved).toMatchObject({ investment_gbp: "1000", opening_gbp: "100", include_export: true });
  await page.getByRole("link", { name: "Overview", exact: true }).click();
  await expect(page.locator("#battery-savings-total")).toHaveText("£103.00");
  await expect(page.locator("#battery-savings-export-energy")).toHaveText("12.345 kWh");
  await expect(page.locator("#battery-savings-export-value")).toHaveText("£2.50");
  await expect(page.locator("#battery-savings-status")).toContainText("incomplete");
  await expect(page.locator("#battery-savings-roi")).toHaveText("-89.7%");
  await expect(page.locator("#battery-savings-countdown")).toHaveText("299 days");
  await expect(page.locator("#battery-savings-date")).toContainText("2026");
  const details = page.locator("#battery-savings-details");
  await expect(details).not.toHaveAttribute("open", "");
  await expect(page.locator("#battery-savings-results")).toBeHidden();
  await page.getByText("Battery savings details", { exact: true }).click();
  await expect(details).toHaveAttribute("open", "");
  await expect(page.locator("#battery-savings-results")).toBeVisible();
  await expect(page.locator("#battery-savings-results")).toContainText("savings are incomplete");
  await expect(page.locator("#battery-savings-results")).toContainText("without filling data gaps");
  await expect(details).toContainText("supplier-reported export");
  await page.getByText("Battery savings details", { exact: true }).click();
  await expect(page.locator("#battery-savings-results")).toBeHidden();
});

test("battery savings errors stay visible while details are collapsed", async ({ page }) => {
  await page.route("**/api/config", async route => {
    const response = await route.fetch();
    const config = await response.json();
    config.foxess_enabled = true;
    await route.fulfill({ response, json: config });
  });
  await page.route("**/api/battery/savings", route => route.fulfill({ status: 503, body: "unavailable" }));
  await page.goto("/");
  await expect(page.locator("#battery-savings-details")).not.toHaveAttribute("open", "");
  await expect(page.locator("#battery-savings-status")).toBeVisible();
  await expect(page.locator("#battery-savings-status")).toContainText("Savings unavailable");
});

test("FoxESS settings redact the key and show sampled battery data", async ({ page }) => {
  let plotted: { from: number; to: number; at: number } | undefined;
  await page.route(/\/api\/battery(?:\?.*)?$/, async route => {
    const config = await (await page.request.get("/api/config")).json();
    const query = new URL(route.request().url()).searchParams;
    const from = Date.parse(query.get("from")!), to = Date.parse(query.get("to")!);
    const at = Math.floor(from + (to - from) * 0.4) + 173;
    plotted = { from, to, at };
    const sample = { read_at: new Date(at).toISOString(), soc_pct: 55, charge_w: 1250,
      discharge_w: 0, export_w: null, import_w: 1250 };
    await route.fulfill({ json: {
      enabled: true, config_revision: config.revision,
      health: { state: "running", error_code: null, reported_at: "2026-01-01T10:00:00Z" },
      from: query.get("from"), to: query.get("to"), retained_from: "2020-01-01T00:00:00Z",
      truncated: false, latest: sample, readings: [sample], recovery: null,
    } });
  });
  await page.goto("/");
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await page.getByLabel("Inverter serial number").fill("H1-TEST");
  await page.getByLabel("Replace FoxESS API key").fill("synthetic-secret");
  await page.getByLabel("Collect FoxESS readings").check();
  await page.getByRole("button", { name: "Save settings" }).click();
  await expect(page.locator("#test-result")).toHaveText("Settings saved.");
  await expect(page.locator("#foxess-key-status")).toContainText("API key saved");
  await expect(page.getByLabel("Replace FoxESS API key")).toHaveValue("");
  expect(JSON.stringify(await (await page.request.get("/api/config")).json())).not.toContain("synthetic-secret");
  await page.getByRole("link", { name: "Overview", exact: true }).click();
  await expect(page.locator("#battery-soc")).toHaveText("55 %");
  await expect(page.locator("#battery-charge")).toHaveText("1,250 W");
  await expect(page.locator("#battery-export")).toHaveText("Unavailable");
  await expect(page.locator("#hero-battery-draw")).toHaveText("0 W");
  await page.getByText("Battery samples in selected window").click();
  await expect(page.locator("#battery-readings tr")).toHaveCount(1);
  const checkOverlay = async (target: string) => {
    const legend = page.locator(`${target} .u-legend`);
    const soc = legend.locator("tr").filter({ hasText: "Battery state of charge (%)" });
    await expect(soc).toBeVisible();
    const overlay = page.locator(`${target} .u-over`);
    await overlay.scrollIntoViewIfNeeded();
    const box = (await overlay.boundingBox())!;
    const { from, to, at } = plotted!;
    await page.mouse.move(box.x + box.width * (at - from) / (to - from), box.y + box.height / 2);
    for (const [label, value] of [["Battery charging (W)", "1,250"],
      ["Battery discharging (W)", "0"], ["Battery state of charge (%)", "55"]]) {
      await expect(legend.locator("tr").filter({ hasText: label }).locator(".u-value")).toHaveText(value);
    }
    const chargeHeight = await page.locator(target).evaluate(element => {
      const canvas = element.querySelector("canvas")!;
      const bounds = canvas.getBoundingClientRect();
      const overlay = element.querySelector(".u-over")!.getBoundingClientRect();
      const ratio = canvas.height / bounds.height;
      const top = Math.round((overlay.top - bounds.top) * ratio);
      const height = Math.floor(overlay.height * ratio);
      const hex = getComputedStyle(element).getPropertyValue("--chart-battery-charge").trim().slice(1);
      const rgb = [0, 2, 4].map(offset => parseInt(hex.slice(offset, offset + 2), 16));
      const pixels = canvas.getContext("2d")!.getImageData(0, top, canvas.width, height).data;
      const rows: number[] = [];
      for (let y = 0; y < height; y++) {
        for (let x = 0; x < canvas.width; x++) {
          const i = (y * canvas.width + x) * 4;
          if (pixels[i + 3] && rgb.every((channel, j) => Math.abs(pixels[i + j] - channel) < 25)) {
            rows.push(y / height);
            break;
          }
        }
      }
      return rows;
    });
    expect(chargeHeight.length).toBeGreaterThan(0);
    // The 1,250 W battery point must sit below the 4,000 W grid line, not on its own scale.
    expect(Math.min(...chargeHeight)).toBeGreaterThan(0.5);
    const expectChartFits = async () => {
      const fits = await page.locator(target).evaluate(element => {
        const chart = element.querySelector(".u-wrap")!.getBoundingClientRect();
        const bounds = element.getBoundingClientRect();
        const style = getComputedStyle(element);
        const right = bounds.right - parseFloat(style.borderRightWidth) - parseFloat(style.paddingRight);
        return chart.right <= right + 1;
      });
      expect(fits).toBe(true);
    };
    await expectChartFits();
    await page.setViewportSize({ width: 375, height: 812 });
    await expect.poll(async () => page.locator(target).evaluate(element =>
      element.querySelector(".u-wrap")!.getBoundingClientRect().width)).toBeLessThan(375);
    await expectChartFits();
    await page.setViewportSize({ width: 1280, height: 720 });
  };
  await checkOverlay("#chart");
  await page.locator("#days a").first().click();
  await checkOverlay("#day-chart");
});

test("battery recovery uses the selected window without starting meter recovery", async ({ page }) => {
  const auth = await (await page.request.get("/api/auth/session")).json();
  const initial = await (await page.request.get("/api/config")).json();
  const configured = await page.request.post("/api/config", {
    headers: { Origin: "http://127.0.0.1:8766", "X-CSRF-Token": auth.csrf_token },
    data: { expected_revision: initial.revision, foxess_serial: "H1-TEST",
      foxess_api_key: "synthetic-secret", foxess_enabled: true, polling_enabled: false },
  });
  expect(configured.ok()).toBeTruthy();
  const config = await configured.json();
  const latest = { read_at: new Date(Date.now() - 600000).toISOString(), soc_pct: 80,
    charge_w: 0, discharge_w: 500, export_w: 0, import_w: 0 };
  const historical = { read_at: new Date(Date.now() - 2 * 86400000).toISOString(), soc_pct: 25,
    charge_w: 1000, discharge_w: null, export_w: null, import_w: 1200 };
  type State = { state: "pending" | "complete"; from: string; cursor: string; to: string;
    samples_received: number; empty_windows: number; expired: boolean; error_code: null;
    retry_at: null; last_attempt_at: null; worker_error: null };
  let state: State | null = null;
  let requested: { from: string; to: string; expected_revision: number } | null = null;
  let meterRequests = 0;
  let failBatteryRead = false;
  page.on("request", request => {
    if (new URL(request.url()).pathname === "/api/recovery" && request.method() === "POST") meterRequests++;
  });
  await page.route(/\/api\/battery(?:\?.*)?$/, async route => {
    if (failBatteryRead) {
      await route.fulfill({ status: 422, json: { detail: "Battery range is unavailable" } });
      return;
    }
    const query = new URL(route.request().url()).searchParams;
    await route.fulfill({ json: {
      enabled: true, config_revision: config.revision,
      health: { state: "running", error_code: null, reported_at: latest.read_at },
      from: query.get("from"), to: query.get("to"), retained_from: "2020-01-01T00:00:00Z",
      truncated: false, latest, readings: state?.state === "complete" ? [historical] : [],
      recovery: state,
    } });
  });
  await page.route("**/api/battery/recovery", async route => {
    if (route.request().method() === "POST") {
      requested = route.request().postDataJSON();
      if (!requested) throw new Error("Missing recovery request");
      state = { state: "pending", from: requested.from, cursor: requested.from, to: requested.to,
        samples_received: 0, empty_windows: 0, expired: false, error_code: null, retry_at: null,
        last_attempt_at: null, worker_error: null };
      await route.fulfill({ status: 202, json: state });
    } else {
      if (!state) throw new Error("Recovery was not requested");
      state = { ...state, state: "complete", cursor: state.to, samples_received: 1 };
      await route.fulfill({ json: { enabled: true, config_revision: config.revision, recovery: state } });
    }
  });
  await page.goto("/");
  const local = (date: Date) => new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
  const base = new Date(); base.setSeconds(17, 0);
  const from = local(new Date(base.getTime() - 3 * 86400000));
  const to = local(new Date(base.getTime() - 86400000));
  await page.getByLabel("From (browser local time)").fill(from);
  await page.getByLabel("To (browser local time)").fill(to);
  await page.getByRole("button", { name: "Apply custom range" }).click();
  await expect(page.locator("#battery-history-note")).toContainText("0 samples");
  await expect(page.locator("#chart")).not.toContainText("Battery state of charge (%)");
  await expect(page.getByRole("button", { name: "Recover missing readings" })).toBeDisabled();
  await page.getByRole("button", { name: "Recover battery history" }).click();
  await expect(page.locator("#battery-recovery-status")).toContainText("queued or running");
  await expect(page.locator("#battery-recovery-status")).toContainText("pass finished", { timeout: 10000 });
  await expect(page.locator("#battery-recovery-status")).toContainText("Missing measurements may remain");
  await expect(page.locator("#battery-history-note")).toContainText("1 sample");
  await expect(page.locator("#chart .u-legend")).toContainText("Battery state of charge (%)");
  await expect(page.locator("#chart .u-legend")).not.toContainText("Battery discharging (W)");
  await expect(page.locator("#battery-soc")).toHaveText("80 %");
  await expect(page.locator("#hero-battery-draw")).toHaveText("500 W");
  await page.getByText("Battery samples in selected window").click();
  await expect(page.locator("#battery-readings")).toContainText("25 %");
  expect(requested).toEqual({ from: new Date(from).toISOString(), to: new Date(to).toISOString(),
    expected_revision: config.revision });
  expect(meterRequests).toBe(0);
  failBatteryRead = true;
  await page.locator("#battery-refresh").click();
  await expect(page.locator("#battery-history-note")).toContainText("unavailable");
  await expect(page.locator("#battery-readings tr")).toHaveCount(0);
  await expect(page.locator("#battery-soc")).toHaveText("Unavailable");
  await expect(page.locator("#hero-battery-draw")).toHaveText("--");
  await expect(page.locator("#chart")).not.toContainText("Battery state of charge (%)");
});
