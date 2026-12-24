import type { NextConfig } from "next";
import { BASE_PATH } from "./src/lib/config";

/**
 * Hanya untuk `next dev`: teruskan /v1 ke mock API atau gateway lokal. Di produksi, Traefik yang mengarahkan
 * /v1 ke gateway, dan aplikasi ini tidak punya rewrite apa pun. Jangan pernah mengarahkannya ke produksi.
 */
const gateway = process.env.NODE_ENV === "development" ? process.env["NYX_GATEWAY_URL"] : undefined;
if (gateway && !["localhost", "127.0.0.1"].includes(new URL(gateway).hostname))
  throw new Error("NYX_GATEWAY_URL harus localhost. Pengembangan tidak boleh memakai API produksi.");

if (BASE_PATH && !/^(\/[a-z0-9-]+)+$/.test(BASE_PATH)) throw new Error('NYXTRADE_BASE_PATH harus kosong atau berbentuk "/nama".');

const config: NextConfig = {
  basePath: BASE_PATH,
  env: { NYXTRADE_BASE_PATH: BASE_PATH },
  output: "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
  /* Aturan proyek ada di CLAUDE.md. Jangan biarkan next dev menulis AGENTS.md. */
  agentRules: false,
  ...(gateway
    ? { rewrites: async () => [{ source: "/v1/:path*", destination: `${gateway}/v1/:path*`, basePath: false as const }] }
    : {}),
};
export default config;
