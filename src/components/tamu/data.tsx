"use client";

import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useEffect, useState, type ReactNode } from "react";
import { Button, Icon } from "@/components/ui/base";
import type { Symbol4 } from "@/components/ui/types";
import { AccessExpiredError, ApiError } from "@/lib/api/errors";
import { publicApi } from "@/lib/api/public";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { BASE_PATH } from "@/lib/config";
import { GuestAlerts } from "./alerts";
import { isClosed, loadBoard } from "@/lib/tamu";

const POLL = 5000;
const retry = (n: number, e: Error) => n < 2 && !(e instanceof ApiError && e.status >= 400 && e.status < 500);

export function GuestData({ children }: { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({ defaultOptions: { queries: { retry, refetchInterval: POLL } } }));
  return (
    <QueryClientProvider client={client}>
      {children}
      <GuestAlerts />
    </QueryClientProvider>
  );
}
export const useBoard = () => useQuery({ queryKey: ["tamu", "papan"], queryFn: ({ signal }) => loadBoard(signal) });
export const useGuestChart = (instrument: Symbol4 | undefined, timeframe: TradingTimeframe, background = false) =>
  useQuery({
    refetchIntervalInBackground: background,
    queryKey: ["tamu", "chart", instrument, timeframe],
    queryFn: ({ signal }) => publicApi.chart({ instrument: instrument!, timeframe, count: 300 }, signal),
    enabled: !!instrument,
  });

export function useNow(ms: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

export const pathOf = (s: Symbol4) => `${BASE_PATH}/tamu/${s.toLowerCase()}`;
/* Tautan biasa, bukan next/link: halaman login tidak boleh ikut dimuat di halaman tamu. */
export const Login = () => (
  <a className="nx-btn nx-btn-primary nx-btn-m" href={`${BASE_PATH}/login`}>
    Masuk
  </a>
);
export const GuestPill = () => (
  <span className="nx-pill nx-pill-idle" style={{ flex: "none" }}>
    <Icon name="eye" size={14} />
    Mode tamu
  </span>
);
export const Notice = () => <p className="caption nx-muted">Analisa di halaman ini bukan saran investasi.</p>;

export function Failed({ error, again }: { error: unknown; again: () => void }) {
  const closed = isClosed(error);
  return (
    <div role="alert" className="ly-empty">
      <div className="label nx-text">{closed ? "Halaman tamu sedang ditutup" : "Data belum bisa dimuat"}</div>
      <div className="caption">
        {closed
          ? "Pemilik mematikan tampilan publik untuk sementara."
          : error instanceof AccessExpiredError
            ? error.message
            : "Server tidak menjawab. Halaman mencoba lagi sendiri."}
      </div>
      <Button variant="neutral" size="s" icon="refresh" onClick={again}>
        Coba lagi
      </Button>
    </div>
  );
}
/** Pembaruan gagal, tetapi data terakhir masih ada. */
export const Stale = ({ at }: { at: string }) => (
  <p role="status" className="caption ly-stale">
    Belum diperbarui. Data dari {at} WIB.
  </p>
);
