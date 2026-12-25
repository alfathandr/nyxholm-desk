import { NextResponse, type NextRequest } from "next/server";

/**
 * CSP dengan nonce per permintaan. Next memberi nonce yang sama ke skripnya, karena itu halaman dirender per
 * permintaan (`connection()` di layout). Header keamanan lain ada di next.config.ts.
 */
export function csp(nonce: string, host: string): string {
  /* Safari lama tidak menganggap ws(s) di host yang sama sebagai 'self'. */
  const ws = /^[a-z0-9.-]+(:\d+)?$/i.test(host) ? ` wss://${host} ws://${host}` : "";
  return [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${process.env.NODE_ENV === "development" ? " 'unsafe-eval'" : ""}`,
    `style-src 'self'${process.env.NODE_ENV === "development" ? " 'unsafe-inline'" : ` 'nonce-${nonce}'`}`,
    "style-src-attr 'unsafe-inline'",
    /* data: untuk pratinjau gambar berbagi. */
    "img-src 'self' data: blob:",
    "font-src 'self'",
    `connect-src 'self'${ws}`,
    "worker-src 'self'",
    "manifest-src 'self'",
    "frame-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

export function proxy(req: NextRequest) {
  const nonce = btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(16))));
  const policy = csp(nonce, req.headers.get("host") ?? "");
  const headers = new Headers(req.headers);
  headers.set("Content-Security-Policy", policy);
  const res = NextResponse.next({ request: { headers } });
  res.headers.set("Content-Security-Policy", policy);
  return res;
}

/* Hanya halaman. Berkas statis dan /v1 tidak lewat sini. */
export const config = { matcher: ["/", "/((?!_next/|v1/|.*\\.[a-z0-9]+$).*)"] };
