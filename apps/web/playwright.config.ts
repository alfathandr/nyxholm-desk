import { existsSync } from "node:fs";
import { defineConfig } from "@playwright/test";
import { at } from "./e2e/base";

const local = "/opt/pw-browsers/chromium";
/** Diisi berarti menguji ke gateway asli. Lihat scripts/uji-gateway.sh. */
const gateway = !!process.env["NYX_GATEWAY_BIN"];
const app = { command: "node scripts/satu-origin.mjs", url: `http://localhost:3100${at("/login")}`, reuseExistingServer: false };

export default defineConfig({
  testDir: gateway ? "e2e/gateway" : "e2e",
  testIgnore: gateway ? [] : ["gateway/**"],
  fullyParallel: !gateway,
  ...(gateway ? { workers: 1 } : {}),
  reporter: "list",
  webServer: gateway
    ? app
    : [{ command: "node scripts/galeri.mjs", url: "http://127.0.0.1:4400/galeri.html", reuseExistingServer: false }, app],
  use: {
    /* Service worker membuat page.route tidak berlaku. Hanya e2e/pwa.spec.ts dan test gateway yang menyalakannya. */
    serviceWorkers: gateway ? "allow" : "block",
    baseURL: "http://localhost:3100",
    reducedMotion: "reduce",
    locale: "id-ID",
    timezoneId: "Asia/Jakarta",
    launchOptions: existsSync(local) ? { executablePath: local } : {},
  },
});
