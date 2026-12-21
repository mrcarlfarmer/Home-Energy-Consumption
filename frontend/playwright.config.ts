import { defineConfig } from "@playwright/test";
import { existsSync } from "node:fs";
import { resolve } from "node:path";

const local = resolve("..", ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const python = existsSync(local) ? `"${local}"` : "python";

export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  use: { baseURL: "http://127.0.0.1:8765", browserName: "chromium" },
  webServer: [{
    command: `${python} "${resolve("..", "tests", "serve.py")}"`,
    url: "http://127.0.0.1:8765/healthz",
    timeout: 30000,
    reuseExistingServer: false,
  }, {
    command: `${python} "${resolve("..", "tests", "serve.py")}" --no-login --port 8766`,
    url: "http://127.0.0.1:8766/healthz",
    timeout: 30000,
    reuseExistingServer: false,
  }, {
    command: `${python} "${resolve("..", "tests", "serve.py")}" --no-login --with-ev --port 8767`,
    url: "http://127.0.0.1:8767/healthz",
    timeout: 30000,
    reuseExistingServer: false,
  }, {
    command: `${python} "${resolve("..", "tests", "serve.py")}" --no-login --with-ev --with-tariff --port 8769`,
    url: "http://127.0.0.1:8769/healthz",
    timeout: 30000,
    reuseExistingServer: false,
  }, {
    command: `${python} "${resolve("..", "tests", "serve.py")}" --no-login --with-ev --with-schedule --port 8770`,
    url: "http://127.0.0.1:8770/healthz",
    timeout: 30000,
    reuseExistingServer: false,
  }, {
    command: `${python} "${resolve("..", "tests", "serve.py")}" --no-login --with-ev --with-tariff --with-schedule --port 8771`,
    url: "http://127.0.0.1:8771/healthz",
    timeout: 30000,
    reuseExistingServer: false,
  }],
});
