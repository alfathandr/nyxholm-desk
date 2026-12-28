import type { NextConfig } from "next";
import { BASE_PATH } from "./src/lib/config";

/**
 * Hanya untuk `next dev`: teruskan /v1 ke mock API atau gateway lokal. Di produksi, Traefik yang mengarahkan
 * /v1 ke gateway, dan aplikasi ini tidak punya rewrite apa pun. Jangan pernah mengarahkannya ke produksi.
 */
const gateway = process.env.NODE_ENV === "development" ? process.env["NYX_GATEWAY_URL"] : undefined;
if (gateway && !["localhost", "127.0.0.1"].includes(new URL(gateway).hostname))
  throw new Error("NYX_GATEWAY_URL harus localhost. Pengembangan tidak boleh memakai API produksi.");

/* Proses build turunan mewarisi nilai ini, jadi halaman dan service worker memakai penanda yang sama. */
process.env.NYXTRADE_BUILD ??= Date.now().toString(36);

if (BASE_PATH && !/^(\/[a-z0-9-]+)+$/.test(BASE_PATH)) throw new Error('NYXTRADE_BASE_PATH harus kosong atau berbentuk "/nama".');

const security = {
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Strict-Transport-Security": "max-age=31536000",
  "Permissions-Policy":
    "camera=(), microphone=(), geolocation=(), payment=(), publickey-credentials-get=(), publickey-credentials-create=(), web-share=(self), clipboard-write=(self)",
  "Cross-Origin-Opener-Policy": "same-origin",
  "Cross-Origin-Resource-Policy": "same-origin",
  "X-Robots-Tag": "noindex, nofollow, noarchive",
};
const list = (h: Record<string, string>) => Object.entries(h).map(([key, value]) => ({ key, value }));

const config: NextConfig = {
  basePath: BASE_PATH,
  env: { NYXTRADE_BASE_PATH: BASE_PATH, NYXTRADE_BUILD: process.env.NYXTRADE_BUILD },
  output: "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
  /* Tanpa ini tiap tick menggambar ulang seluruh terminal, dan chart di ponsel tersendat. */
  reactCompiler: true,
  /* Aturan proyek ada di CLAUDE.md. Jangan biarkan next dev menulis AGENTS.md. */
  agentRules: false,
  headers: async () => [
    { source: "/:path*", headers: list(security) },
    {
      source: "/offline.html",
      headers: list({
        "Content-Security-Policy":
          "default-src 'none'; style-src 'unsafe-inline'; font-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
      }),
    },
  ],
  /* Isi halaman tidak memuat data, jadi hasil prefetch boleh dipakai lama. Pindah layar tetap bisa saat offline. */
  experimental: {
    staleTimes: { dynamic: 86_400, static: 86_400 },
    optimizePackageImports: ["@tabler/icons-react"],
  },
  ...(gateway
    ? { rewrites: async () => [{ source: "/v1/:path*", destination: `${gateway}/v1/:path*`, basePath: false as const }] }
    : {}),
};
export default config;
