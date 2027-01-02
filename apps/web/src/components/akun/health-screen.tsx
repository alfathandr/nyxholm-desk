"use client";

import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { cx } from "@/components/ui/base";
import { Load } from "@/components/layar/parts";
import { healthApi, type EngineHealth, type SystemHealth } from "@/lib/api/health";
import { duration, EMPTY, memory } from "@/lib/format";
import { Screen, when } from "./frame";
import { AdminOnly, ENGINE } from "./users-screen";

/** Cadangan dibuat sekali sehari. Lebih dari ini berarti satu jadwal terlewat. */
const BACKUP_LATE_HOURS = 26;

export const HealthScreen = () => (
  <AdminOnly>
    <Health />
  </AdminOnly>
);

function Health() {
  const q = useQuery({ queryKey: ["kesehatan"], queryFn: ({ signal }) => healthApi.get(signal), refetchInterval: 15_000 });
  return (
    <Screen title="Kesehatan server">
      <Load name="Kesehatan server" of={q}>
        {q.data ? <Body data={q.data} now={q.dataUpdatedAt} /> : null}
      </Load>
    </Screen>
  );
}

type Row = [label: string, value: string, bad?: boolean];
const Stats = ({ rows }: { rows: Row[] }) => (
  <dl className="nx-stats">
    {rows.map(([label, value, bad]) => (
      <div key={label}>
        <dt className="caption nx-muted">{label}</dt>
        <dd className={cx("num-md nx-num", bad && "nx-down")}>{value}</dd>
      </div>
    ))}
  </dl>
);
const Card = ({ title, children }: { title: string; children: ReactNode }) => (
  <section className="nx-card" aria-label={title}>
    <h2 className="heading ly-break">{title}</h2>
    {children}
  </section>
);
const Warn = ({ children }: { children: ReactNode }) => (
  <p role="status" className="label nx-down">
    {children}
  </p>
);

function Body({ data: d, now }: { data: SystemHealth; now: number }) {
  const age = d.backup ? (now - Date.parse(d.backup.finishedAt)) / 1000 : null;
  const late = age === null || age > BACKUP_LATE_HOURS * 3600;
  const tight = d.memoryAvailableBytes !== null && d.maxEngineBytes !== null && d.memoryAvailableBytes < d.maxEngineBytes;
  return (
    <>
      <Card title="Server">
        <Stats
          rows={[
            ["Memori tersedia", d.memoryAvailableBytes === null ? EMPTY : memory(d.memoryAvailableBytes), tight],
            ["Batas per engine", d.maxEngineBytes === null ? EMPTY : memory(d.maxEngineBytes)],
            ["Ukuran database", memory(d.database.bytes)],
          ]}
        />
        {tight ? <Warn>Memori tidak cukup untuk menyalakan satu engine lagi. Engine yang mati bisa gagal menyala kembali.</Warn> : null}
        {d.supervisorReporting ? null : <Warn>Container engine tidak melapor. Keadaan engine di bawah tidak diketahui.</Warn>}
        <p className="caption nx-muted ly-break">Versi gateway: {d.version || EMPTY}</p>
      </Card>
      <Card title="Cadangan database">
        <Stats
          rows={[
            ["Terakhir berhasil", d.backup ? when(d.backup.finishedAt) : EMPTY],
            ["Umur", age === null ? EMPTY : duration(Math.max(0, age)), late],
            ["Ukuran", d.backup ? memory(d.backup.bytes) : EMPTY],
          ]}
        />
        {d.backup === null ? (
          <Warn>Belum ada cadangan yang tercatat.</Warn>
        ) : late ? (
          <Warn>Cadangan terakhir lebih dari {BACKUP_LATE_HOURS} jam yang lalu. Periksa cadangan.log di server.</Warn>
        ) : null}
      </Card>
      {d.engines.map((e, i) => (
        <Engine key={i} engine={e} />
      ))}
      {d.engines.length ? (
        <p className="caption nx-muted">
          Menyala ulang dihitung sejak container engine menyala, sambung ulang sejak engine itu menyala. Harga berhenti saat pasar tutup.
        </p>
      ) : (
        <p className="caption nx-muted">Belum ada engine.</p>
      )}
    </>
  );
}

const FEED: Record<NonNullable<EngineHealth["feed"]>["status"], string> = {
  connected: "Tersambung",
  reconnecting: "Menyambung ulang",
  connecting: "Sedang menyambung",
  error: "Gagal",
  not_configured: "Tanpa akun",
};

function Engine({ engine: e }: { engine: EngineHealth }) {
  const on = e.state === "running";
  const f = on ? e.feed : null;
  return (
    <Card title={`Engine ${e.userName}${e.accountAlias ? `, ${e.accountAlias}` : ""}`}>
      <p className={cx("label", on ? "nx-up" : "nx-down")}>{ENGINE[e.state]}</p>
      <Stats
        rows={[
          ["Menyala selama", on ? duration(e.uptimeSeconds) : EMPTY],
          ["Memori", on && e.rssBytes ? memory(e.rssBytes) : EMPTY],
          ["Menyala ulang", e.state === "unknown" ? EMPTY : `${e.restarts} kali`],
          ["Exness", f ? FEED[f.status] : EMPTY, f?.status === "error" || f?.status === "reconnecting"],
          ["Sambung ulang", f ? `${f.reconnects} kali` : EMPTY],
          ["Harga terakhir", f && f.priceAgeSeconds !== null ? `${duration(f.priceAgeSeconds)} lalu` : EMPTY],
        ]}
      />
    </Card>
  );
}
