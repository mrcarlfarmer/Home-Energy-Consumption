import { expect, test } from "@playwright/test";

test.use({ baseURL: "http://127.0.0.1:8766" });

test("shows supplier export slots and unavailable prices", async ({ page }) => {
  let requests = 0;
  let requestedDate: string | null = null;
  await page.route("**/api/export/today**", async route => {
    requests++;
    requestedDate = new URL(route.request().url()).searchParams.get("date");
    await route.fulfill({ json: {
      date: "2026-12-23", timezone: "Europe/London", available_slots: 2, expected_slots: 4,
      energy_kwh: 1.234, value_gbp: null, pricing_error: false,
      slots: [
        { from: "2026-12-23T16:30:00Z", to: "2026-12-23T17:00:00Z",
          energy_kwh: 1, rate_pence_per_kwh: 24.68, value_gbp: 0.2468 },
        { from: "2026-12-23T17:00:00Z", to: "2026-12-23T17:30:00Z",
          energy_kwh: 0.234, rate_pence_per_kwh: null, value_gbp: null },
      ],
    } });
  });
  await page.goto("/");
  await expect(page.locator("#export-energy")).toHaveText("1.234 kWh");
  await expect(page.locator("#export-value")).toHaveText("Unavailable");
  await expect(page.locator("#export-status")).toContainText("2 of 4 completed half-hours");
  await expect(page.locator("#export-slots tr")).toHaveCount(2);
  await expect(page.locator("#export-slots tr").first()).toContainText("£0.2468");
  await expect(page.locator("#export-slots tr").last()).toContainText("Unavailable");
  await page.locator("#export-refresh").click();
  await expect.poll(() => requests).toBe(2);
  await page.getByLabel("Export date").fill("2026-12-22");
  await expect.poll(() => requestedDate).toBe("2026-12-22");
});
