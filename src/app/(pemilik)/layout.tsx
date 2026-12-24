"use client";

import { useEffect, type ReactNode } from "react";
import { startSession } from "@/lib/session";

/** Semua rute yang memakai sesi pemilik. Rute tamu berada di luar grup ini. */
export default function OwnerLayout({ children }: { children: ReactNode }) {
  useEffect(() => startSession(), []);
  return children;
}
