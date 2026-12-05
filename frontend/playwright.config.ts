import { defineConfig, devices } from "@playwright/test";
import { WEB_ORIGIN } from "./e2e/stack";

// make test-e2e. The global setup starts the API, the replay worker and Vite on their
// own ports and database (e2e/global-setup.ts); nothing is reused.
export default defineConfig({
  testDir: "e2e",
  globalSetup: "./e2e/global-setup.ts",
  workers: 1, // one worker process drains the queue; one active run per project
  retries: 0, // a flaky e2e test should fail loudly, not pass on its second try
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: { baseURL: WEB_ORIGIN, trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
