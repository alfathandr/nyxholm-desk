"use client";

import type { ReactNode } from "react";
import { DeskProvider } from "@/components/layar/shell";
import { SessionGate } from "@/components/masuk/session-gate";
import "@/styles/layar.css";

export default function DeskLayout({ children }: { children: ReactNode }) {
  return (
    <SessionGate>
      <DeskProvider>{children}</DeskProvider>
    </SessionGate>
  );
}
