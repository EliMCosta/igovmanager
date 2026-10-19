const { defineConfig, devices } = require("@playwright/test");

module.exports = defineConfig({
  testDir: ".",
  testMatch: "**/*.spec.js",
  fullyParallel: false,
  forbidOnly: true,
  globalSetup: require.resolve("./preflight.cjs"),
  retries: 0,
  workers: 1,
  outputDir: "../../artifacts/tests/acceptance/results",
  reporter: [
    ["line"],
    ["html", { outputFolder: "../../artifacts/tests/acceptance/report", open: "never" }],
  ],
  use: {
    baseURL: process.env.ACCEPTANCE_BASE_URL || "http://proxy:8080",
    locale: "en-US",
    timezoneId: "America/Sao_Paulo",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    { name: "firefox", use: { ...devices["Desktop Firefox"] } },
    {
      name: "webkit",
      use: {
        ...devices["Desktop Safari"],
        ...(process.env.PLAYWRIGHT_WEBKIT_WS_ENDPOINT
          ? { connectOptions: { wsEndpoint: process.env.PLAYWRIGHT_WEBKIT_WS_ENDPOINT } }
          : {}),
      },
    },
  ],
});
