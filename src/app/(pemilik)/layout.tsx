"use client";

import { useEffect, type ReactNode } from "react";
import { BASE_PATH } from "@/lib/config";
import { startPwa } from "@/lib/pwa";
import { startSession } from "@/lib/session";

/** Semua rute yang memakai sesi pemilik. Rute tamu berada di luar grup ini. */
export default function OwnerLayout({ children }: { children: ReactNode }) {
  useEffect(() => startSession(), []);
  useEffect(() => startPwa(), []);
  return (
    <>
      {/* Cloudflare Access memeriksa cookie, dan manifest diminta tanpa cookie bila atribut ini tidak ada. */}
      <link rel="manifest" href={`${BASE_PATH}/manifest.webmanifest`} crossOrigin="use-credentials" />
      {children}
    </>
  );
}
