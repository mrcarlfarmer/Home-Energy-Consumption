import { expect, test } from "@playwright/test";

test.use({ baseURL: "http://127.0.0.1:8766" });

test("FoxESS settings redact the key and show sampled battery data", async ({ page }) => {
  await page.route("**/api/battery", async route => {
    await route.fulfill({ json: {
      health: { state: "running", error_code: null, reported_at: "2026-01-01T10:00:00Z" },
      readings: [
        { read_at: "2026-01-01T10:00:00Z", soc_pct: 55, charge_w: 1250,
          discharge_w: 0, export_w: null, import_w: 1250 },
      ],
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
  await page.getByText("Recent battery samples").click();
  await expect(page.locator("#battery-readings tr")).toHaveCount(1);
});
