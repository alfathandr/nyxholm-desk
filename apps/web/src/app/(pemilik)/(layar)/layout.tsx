"use client";

import type { ReactNode } from "react";
import { NotReady } from "@/components/akun/not-ready";
import { DeskProvider } from "@/components/layar/shell";
import { SessionGate } from "@/components/masuk/session-gate";
import { useSession } from "@/lib/session";
import "@/styles/layar.css";

export default function DeskLayout({ children }: { children: ReactNode }) {
  return (
    <SessionGate>
      <Desk>{children}</Desk>
    </SessionGate>
  );
}

/** `key`: data satu pengguna tidak boleh tersisa saat pengguna lain masuk di browser yang sama. */
function Desk({ children }: { children: ReactNode }) {
  const { user } = useSession();
  if (!user) return null;
  return user.tradingReady ? (
    <DeskProvider key={user.id}>{children}</DeskProvider>
  ) : (
    <NotReady key={user.id}>{children}</NotReady>
  );
}
