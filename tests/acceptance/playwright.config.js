const { defineConfig, devices } = require("@playwright/test");
const path = require("node:path");
const output = path.resolve(process.env.ACCEPTANCE_OUTPUT_DIR || path.join(__dirname, "../../artifacts/tests/acceptance"));

module.exports = defineConfig({
  testDir: ".",
  testMatch: "**/*.spec.js",
  fullyParallel: false,
  forbidOnly: true,
  globalSetup: require.resolve("./preflight.cjs"),
  // Each integrated journey may authenticate several people and wait for background work.
  timeout: 120000,
  retries: 0,
  workers: 1,
  outputDir: path.join(output, "results"),
  reporter: [
    ["line"],
    ["html", { outputFolder: path.join(output, "report"), open: "never" }],
    ["json", { outputFile: path.join(output, "results.json") }],
  ],
  use: {
    actionTimeout: 30000,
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
