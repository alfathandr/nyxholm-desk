import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { BUILD } from "@/lib/config";

/**
 * Dibuat saat build. Penanda build membuat isinya berubah di setiap versi, sehingga browser tahu ada versi baru.
 * `no-cache` penting: Cloudflare menyimpan berkas .js secara bawaan.
 */
export const dynamic = "force-static";

export async function GET(): Promise<Response> {
  const body = await readFile(join(process.cwd(), "src/pwa/sw.js"), "utf8");
  return new Response(`const BUILD = ${JSON.stringify(BUILD)};\n${body}`, {
    headers: { "Content-Type": "text/javascript; charset=utf-8", "Cache-Control": "no-cache" },
  });
}
