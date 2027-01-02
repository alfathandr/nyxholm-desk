/**
 * Satu origin untuk test, dengan pembagian path seperti Traefik di produksi:
 *   /v1        gateway
 *   sisanya    aplikasi ini (hasil `pnpm build`)
 * Bila aplikasi di-build dengan NYXTRADE_BASE_PATH, hanya path itu yang ke aplikasi ini dan sisanya 404.
 * Path-nya dibaca dari hasil build. Header diteruskan apa adanya, termasuk Origin dan Host.
 *
 * Tanpa variabel, /v1 dijawab mock API. Bila NYX_GATEWAY_BIN diisi, program itulah yang menjawab. Database dan
 * kuncinya disiapkan scripts/uji-gateway.sh.
 */
import { spawn } from "node:child_process";
import { cp, readFile, rm } from "node:fs/promises";
import http from "node:http";
import net from "node:net";
import { fileURLToPath } from "node:url";

const port = Number(process.env.PORT ?? 3100);
const origin = `http://localhost:${port}`;
const root = fileURLToPath(new URL("..", import.meta.url));
const { NYX_GATEWAY_BIN: gatewayBin } = process.env;
const { basePath } = JSON.parse(await readFile(`${root}/.next/routes-manifest.json`, "utf8"));
const APP = 4501;
const GATEWAY = 4480;

const children = [];
const run = (cmd, args, opt) => {
  const c = spawn(cmd, args, { stdio: ["ignore", "ignore", "inherit"], ...opt, env: { ...process.env, ...opt.env } });
  c.on("exit", (code) => code && (console.error(`${cmd} berhenti (${code})`), stop(1)));
  children.push(c);
};
const stop = (code) => (children.forEach((c) => c.kill()), process.exit(code));
process.on("SIGTERM", () => stop(0));
process.on("SIGINT", () => stop(0));

const standalone = `${root}/.next/standalone`;
await rm(`${standalone}/.next/static`, { recursive: true, force: true });
await cp(`${root}/.next/static`, `${standalone}/.next/static`, { recursive: true });
await cp(`${root}/public`, `${standalone}/public`, { recursive: true });
run(process.execPath, [`${standalone}/server.js`], { env: { PORT: String(APP), HOSTNAME: "127.0.0.1" } });

if (gatewayBin) run(gatewayBin, [], { env: { NYX_HTTP_ADDR: `127.0.0.1:${GATEWAY}`, NYX_APP_ORIGIN: origin } });
else {
  /* Dipakai banyak test bersamaan, jadi instrumennya tidak boleh diganti salah satunya. */
  const mock = await (await import("../tests/mock/server.ts")).startMock(GATEWAY);
  mock.edit((s) => void (s.pinned = true));
}

const under = (url, prefix) => url === prefix || url.startsWith(`${prefix}/`) || url.startsWith(`${prefix}?`);
const target = (url) => {
  if (under(url, "/v1") || under(url, "/__mock")) return GATEWAY;
  return !basePath || under(url, basePath) ? APP : null;
};

/* POST /__tunda?ms=1500 menahan jawaban refresh berikutnya: server sudah memutar cookie, browser belum menerimanya. */
let hold = 0;

/* Cookie `uji_versi` membuat service worker terlihat seperti dari build lain, hanya untuk browser yang mengirimnya. */
const otherBuild = (req) => under(req.url, `${basePath}/sw.js`) && /uji_versi=([a-z0-9]+)/.exec(req.headers.cookie ?? "")?.[1];

const server = http.createServer((req, res) => {
  if (under(req.url, "/__tunda")) {
    hold = Number(new URL(req.url, origin).searchParams.get("ms"));
    return res.writeHead(204).end();
  }
  const to = target(req.url);
  if (!to) return res.writeHead(404).end();
  const up = http.request({ host: "127.0.0.1", port: to, method: req.method, path: req.url, headers: otherBuild(req) ? { cookie: "" } : req.headers }, (r) => {
    const wait = req.url === "/v1/auth/refresh" ? hold : 0;
    if (wait) hold = 0;
    const build = otherBuild(req);
    if (build) {
      let body = "";
      r.setEncoding("utf8").on("data", (c) => (body += c));
      r.on("end", () => {
        res.writeHead(200, { "Content-Type": "text/javascript", "Cache-Control": "no-cache" });
        res.end(body.replace(/^const BUILD = .*;/, `const BUILD = "${build}";`));
      });
      return;
    }
    setTimeout(() => {
      res.writeHead(r.statusCode, r.rawHeaders);
      r.pipe(res);
    }, wait);
  });
  up.on("error", () => (res.headersSent ? res.destroy() : res.writeHead(502).end()));
  res.on("close", () => up.destroy());
  req.pipe(up);
});
server.on("upgrade", (req, socket, head) => {
  const to = target(req.url);
  if (!to) return socket.destroy();
  const up = net.connect(to, "127.0.0.1", () => {
    const h = [];
    for (let i = 0; i < req.rawHeaders.length; i += 2) h.push(`${req.rawHeaders[i]}: ${req.rawHeaders[i + 1]}`);
    up.write(`${req.method} ${req.url} HTTP/1.1\r\n${h.join("\r\n")}\r\n\r\n`);
    up.write(head);
    up.pipe(socket).pipe(up);
  });
  up.on("error", () => socket.destroy());
  socket.on("error", () => up.destroy());
});

const ready = async (url) => {
  for (let i = 0; i < 120; i++) {
    if (
      await fetch(url).then(
        (r) => r.status < 500,
        () => false,
      )
    )
      return;
    await new Promise((r) => setTimeout(r, 250));
  }
  console.error(`${url} tidak siap`);
  stop(1);
};
await Promise.all([
  ready(`http://127.0.0.1:${APP}${basePath}/login`),
  ready(`http://127.0.0.1:${GATEWAY}/`),
]);
server.listen(port, "localhost", () => console.log(`Satu origin: ${origin}`));
