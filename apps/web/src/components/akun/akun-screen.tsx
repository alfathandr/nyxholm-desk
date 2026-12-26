"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { authApi, type DeviceSession } from "@/lib/api/auth";
import { logout, logoutEverywhere, useSession } from "@/lib/session";
import { ExnessAccounts } from "./exness";
import { Screen, useTask, when } from "./frame";
import { Notifications } from "./notifications";

const KEY = ["akun", "perangkat"];
export const RULE = "12 sampai 128 karakter.";
export const goodLength = (p: string) => [...p].length >= 12 && [...p].length <= 128;

export function AccountScreen() {
  const { user } = useSession();
  if (!user) return null;
  return (
    <Screen title="Akun">
      <section className="nx-card" aria-label="Identitas">
        <h2 className="heading">{user.name}</h2>
        <p className="body nx-muted ly-break">
          {user.email} · {user.role === "admin" ? "Admin" : "Pengguna"}
        </p>
      </section>
      <ExnessAccounts />
      {user.tradingReady ? <Notifications /> : null}
      <Devices />
      <Password email={user.email} />
    </Screen>
  );
}

function Devices() {
  const client = useQueryClient();
  const list = useQuery({ queryKey: KEY, queryFn: ({ signal }) => authApi.sessions(signal) });
  const { run, busy, off, note } = useTask();
  const after = () => client.invalidateQueries({ queryKey: KEY });
  const others = (list.data ?? []).some((d) => !d.current);
  const place = (d: DeviceSession) => [d.ip, d.country].filter(Boolean).join(", ");
  return (
    <section className="nx-card" aria-label="Perangkat yang masuk">
      <h2 className="heading">Perangkat yang masuk</h2>
      <Load name="Perangkat" as="lines" of={list}>
        {(list.data ?? []).map((d) => (
          <div key={d.id} className="ly-row nx-row">
            <div className="nx-grow" style={{ display: "grid", gap: 2 }}>
              <span className="label">{d.deviceLabel}</span>
              <span className="caption nx-muted ly-break">
                {d.current ? "Perangkat ini" : `Terakhir aktif ${when(d.lastSeenAt)}`}
                {place(d) ? ` · ${place(d)}` : ""}
              </span>
            </div>
            {d.current ? null : (
              <Button
                variant="neutral"
                aria-label={`Keluarkan ${d.deviceLabel}, masuk ${when(d.createdAt)}`}
                disabled={off}
                onClick={() => void run(() => authApi.revoke(d.id).finally(after), "Perangkat dikeluarkan.")}
              >
                Keluarkan
              </Button>
            )}
          </div>
        ))}
      </Load>
      {others ? (
        <Button
          variant="neutral"
          block
          disabled={off}
          onClick={() => void run(() => authApi.revokeOthers().finally(after), "Semua perangkat lain sudah keluar.")}
        >
          Keluarkan perangkat lain
        </Button>
      ) : null}
      <Button variant="neutral" block disabled={off} onClick={() => void run(logout, "")}>
        Keluar dari perangkat ini
      </Button>
      <Button variant="danger" block loading={busy} disabled={off} onClick={() => void run(logoutEverywhere, "")}>
        Keluar dari semua perangkat
      </Button>
      {note}
    </section>
  );
}

function Password({ email }: { email: string }) {
  const client = useQueryClient();
  const [now, setNow] = useState("");
  const [next, setNext] = useState("");
  const { run, busy, off, note } = useTask();
  const save = async () => {
    const done = "Password diganti. Perangkat lain sudah dikeluarkan.";
    if (!(await run(() => authApi.changePassword(now, next), done))) return;
    setNow("");
    setNext("");
    void client.invalidateQueries({ queryKey: KEY });
  };
  return (
    <form
      className="nx-card"
      aria-label="Ganti password"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <h2 className="heading">Ganti password</h2>
      {/* Pengelola password perlu tahu akun mana yang passwordnya berubah. */}
      <input type="text" name="username" autoComplete="username" value={email} readOnly hidden />
      <TextField label="Password sekarang" type="password" autoComplete="current-password" value={now} onChange={setNow} disabled={busy} />
      <TextField label="Password baru" hint={RULE} type="password" autoComplete="new-password" value={next} onChange={setNext} disabled={busy} />
      <Button type="submit" block loading={busy} disabled={off || !now || !goodLength(next)}>
        Simpan password baru
      </Button>
      {note}
    </form>
  );
}
