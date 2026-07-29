import { defineConfig, devices } from "@playwright/test";

/**
 * E2E against the running compose stack.
 *
 * Deliberately no `webServer`: these tests drive the *real* stack with real
 * connectors and a real model, so spawning a throwaway server would test
 * something other than what gets deployed.
 */
export default defineConfig({
  testDir: "./tests/e2e",
  // Serial. The tests share one workspace and one rate-limit bucket, and the
  // free model is slow enough that parallel runs would just queue anyway.
  workers: 1,
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["github"], ["html", { open: "never" }]] : [["list"]],
  timeout: 60_000,
  expect: { timeout: 10_000 },
  use: {
    baseURL: process.env.BASE_URL ?? "http://localhost:8000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
