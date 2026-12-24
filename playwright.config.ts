import { existsSync } from "node:fs";
import { defineConfig } from "@playwright/test";

const local = "/opt/pw-browsers/chromium";

export default defineConfig({
  testDir: "e2e",
  fullyParallel: true,
  reporter: "list",
  webServer: { command: "node scripts/galeri.mjs", url: "http://127.0.0.1:4400/galeri.html", reuseExistingServer: false },
  use: {
    reducedMotion: "reduce",
    locale: "id-ID",
    timezoneId: "Asia/Jakarta",
    launchOptions: existsSync(local) ? { executablePath: local } : {},
  },
});
