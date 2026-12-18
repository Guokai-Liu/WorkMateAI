import { defineConfig } from "@playwright/test";

const baseURL = "http://127.0.0.1:18165";

export default defineConfig({
  testDir: "./e2e",
  testMatch: "policy-agent.e2e.ts",
  workers: 1,
  timeout: 70000,
  use: {
    baseURL,
    channel: "chrome",
    locale: "zh-CN",
    launchOptions: {
      args: [
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--no-proxy-server",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
      ],
    },
  },
  webServer: {
    command: "python -IBu ../scripts/offline_demo.py --policy-agent",
    env: { WM_PROVIDER: "mock" },
    url: baseURL + "/api/v1/health",
    reuseExistingServer: false,
    gracefulShutdown: { signal: "SIGTERM", timeout: 8000 },
    timeout: 120000,
  },
});
