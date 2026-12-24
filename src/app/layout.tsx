import type { Metadata, Viewport } from "next";
import { connection } from "next/server";
import type { ReactNode } from "react";
import { BASE_PATH } from "@/lib/config";
import "@/styles/tokens.css";
import "@/styles/ui.css";

export const metadata: Metadata = {
  title: "Nyxholm Trading",
  robots: { index: false, follow: false },
  icons: { icon: `${BASE_PATH}/icon-192.png`, apple: `${BASE_PATH}/apple-touch-icon.png` },
  appleWebApp: { capable: true, title: "Nyxholm", statusBarStyle: "black-translucent" },
};
export const viewport: Viewport = { width: "device-width", initialScale: 1, viewportFit: "cover", themeColor: "#050706" };

export default async function RootLayout({ children }: { children: ReactNode }) {
  /* Dirender per permintaan supaya skrip Next mendapat nonce CSP dari src/proxy.ts. */
  await connection();
  return (
    <html lang="id" data-theme="dark">
      <head>
        {/* Cloudflare Access memeriksa cookie, dan manifest diminta tanpa cookie bila atribut ini tidak ada. */}
        <link rel="manifest" href={`${BASE_PATH}/manifest.webmanifest`} crossOrigin="use-credentials" />
      </head>
      <body>{children}</body>
    </html>
  );
}
