import { expect, test } from "@playwright/test";
import { exportChartData } from "../src/export-chart";

test.use({ baseURL: "http://127.0.0.1:8767" });

test("export chart preserves zero readings and missing half-hours", () => {
  const start = Date.parse("2026-01-01T00:00:00Z");
  const slot = (offset: number, energy: number) => ({
    from: new Date(start + offset * 1800000).toISOString(),
    to: new Date(start + (offset + 1) * 1800000).toISOString(), energy_kwh: energy,
  });
  const [times, values] = exportChartData([slot(0, 0.3), slot(1, 0), slot(3, 0.5)]);
  expect(values).toEqual([0.3, 0.3, 0, 0, null, 0.5, 0.5]);
  expect(times[4]).toBe((start + 2.5 * 1800000) / 1000);
});

test("plots available export half-hours on overview and daily charts", async ({ page }) => {
  let available = true;
  let failing = false;
  await page.route("**/api/export/history?**", async route => {
    if (failing) {
      await route.fulfill({ status: 503, json: { detail: "Supplier unavailable" } });
      return;
    }
    const query = new URL(route.request().url()).searchParams;
    const from = query.get("from")!, to = query.get("to")!;
    const start = Math.ceil(Date.parse(from) / 1800000) * 1800000;
    const slot = (offset: number, energy: number) => ({
      from: new Date(start + offset * 1800000).toISOString(),
      to: new Date(start + (offset + 1) * 1800000).toISOString(), energy_kwh: energy,
    });
    await route.fulfill({ json: { from, to, slots: available ? [slot(0, 0.123), slot(2, 0.5)] : [] } });
  });
  await page.goto("/");
  await expect(page.locator("#chart .u-legend")).toContainText("Grid export per half-hour (kWh)");
  await expect(page.locator("#export-chart-status")).toContainText("Missing slots are gaps");
  await page.locator("#days a").first().click();
  await expect(page.locator("#day-chart .u-legend")).toContainText("Grid export per half-hour (kWh)");
  await expect(page.locator("#day-export-status")).toContainText("Missing slots are gaps");
  await page.locator("#day-back").click();
  available = false;
  await page.getByRole("button", { name: "Refresh graph" }).click();
  await expect(page.locator("#export-chart-status")).toHaveText("No supplier export readings are available for this window.");
  await expect(page.locator("#chart .u-legend")).not.toContainText("Grid export per half-hour");
  failing = true;
  await page.getByRole("button", { name: "Refresh graph" }).click();
  await expect(page.locator("#export-chart-status")).toContainText("Export history unavailable");
  await expect(page.locator("#chart .u-legend")).toContainText("Sampled peak");
});
