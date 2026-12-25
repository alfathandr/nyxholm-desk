import type { Page } from "@playwright/test";
import WebSocket from "ws";
import { startMock, type MockServer } from "../tests/mock/server";

/** Aksi mengubah keadaan server, jadi setiap test aksi memakai mock sendiri. Origin dan path halaman tidak berubah. */
export async function ownServer(page: Page): Promise<MockServer> {
  const mock = await startMock();
  await page.route("**/v1/**", async (r) => {
    const u = new URL(r.request().url());
    try {
      await r.fulfill({ response: await r.fetch({ url: mock.url + u.pathname + u.search, maxRedirects: 0 }) });
    } catch {
      await r.abort().catch(() => undefined);
    }
  });
  await page.routeWebSocket(/\/v1\/trading\/ws/, (ws) => {
    const up = new WebSocket(mock.url.replace("http", "ws") + new URL(ws.url()).pathname + new URL(ws.url()).search);
    up.on("message", (m) => ws.send(String(m)));
    up.on("close", () => void ws.close().catch(() => undefined));
    up.on("error", () => undefined);
    ws.onClose(() => up.close());
  });
  return mock;
}
