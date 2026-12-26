"use client";

import { useEffect, type ReactNode } from "react";
import { BASE_PATH } from "@/lib/config";
import { startPwa } from "@/lib/pwa";
import { startSession } from "@/lib/session";

/** Semua rute yang memakai sesi login. Rute tamu berada di luar grup ini. */
export default function OwnerLayout({ children }: { children: ReactNode }) {
  useEffect(() => startSession(), []);
  useEffect(() => startPwa(), []);
  return (
    <>
      <link rel="manifest" href={`${BASE_PATH}/manifest.webmanifest`} />
      {children}
    </>
  );
}
