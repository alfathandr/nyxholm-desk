"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, Segmented } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { authApi, type DeviceSession } from "@/lib/api/auth";
import { goodLength, RULE } from "@/lib/password";
import { logout, logoutEverywhere, renew, useSession } from "@/lib/session";
import { ExnessAccounts } from "./exness";
import { ExnessSettings } from "./exness-settings";
import { Screen, useTask, when } from "./frame";
import { Notifications } from "./notifications";

const KEY = ["akun", "perangkat"];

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
      {user.tradingReady ? <ExnessSettings /> : null}
      {user.tradingReady ? <Notifications /> : null}
      <Devices />
      <Phone phone={user.phone} />
      <Password email={user.email} phone={user.phone} />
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

/** Nomor tujuan kode password. Terpisah dari nomor penerima notifikasi trading. */
function Phone({ phone }: { phone: string }) {
  const [next, setNext] = useState("");
  const [password, setPassword] = useState("");
  const { run, busy, off, note } = useTask();
  const save = async () => {
    if (!(await run(() => authApi.changePhone(next, password).then(renew), "Nomor WhatsApp tersimpan."))) return;
    setNext("");
    setPassword("");
  };
  return (
    <form
      className="nx-card"
      aria-label="Nomor WhatsApp"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <h2 className="heading">Nomor WhatsApp</h2>
      <p className="body nx-muted nx-num">{phone ? `Kode password dikirim ke ${phone}.` : "Belum ada nomor untuk menerima kode password."}</p>
      <TextField label="Nomor baru" type="tel" autoComplete="tel" value={next} onChange={setNext} disabled={busy} maxLength={30} />
      <TextField label="Password sekarang" type="password" autoComplete="current-password" value={password} onChange={setPassword} disabled={busy} />
      <Button type="submit" variant="neutral" block loading={busy} disabled={off || !next.trim() || !password}>
        Simpan nomor
      </Button>
      {note}
    </form>
  );
}

function Password({ email, phone }: { email: string; phone: string }) {
  const client = useQueryClient();
  /* Kode menggantikan password sekarang, misalnya saat password itu lupa. */
  const [way, setWay] = useState<"code" | "now">(phone ? "code" : "now");
  const [proof, setProof] = useState("");
  const [next, setNext] = useState("");
  const { run, busy, off, note } = useTask();
  const save = async () => {
    const done = "Password diganti. Perangkat lain sudah dikeluarkan.";
    const by = way === "code" ? { code: proof.trim() } : { currentPassword: proof };
    if (!(await run(() => authApi.changePassword(by, next), done))) return;
    setProof("");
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
      {phone ? (
        <Segmented
          label="Cara memastikan ini Anda"
          options={[
            { value: "code", label: "Kode WhatsApp" },
            { value: "now", label: "Password sekarang" },
          ]}
          value={way}
          onChange={(v) => {
            setWay(v);
            setProof("");
          }}
          disabled={busy}
        />
      ) : null}
      {way === "code" ? (
        <>
          <Button
            variant="neutral"
            block
            disabled={off}
            onClick={() => void run(() => authApi.sendCode(email), `Kode dikirim ke WhatsApp ${phone}. Berlaku 10 menit.`)}
          >
            Kirim kode ke WhatsApp
          </Button>
          <TextField
            label="Kode dari WhatsApp"
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            value={proof}
            onChange={setProof}
            disabled={busy}
          />
        </>
      ) : (
        <TextField label="Password sekarang" type="password" autoComplete="current-password" value={proof} onChange={setProof} disabled={busy} />
      )}
      <TextField label="Password baru" hint={RULE} type="password" autoComplete="new-password" value={next} onChange={setNext} disabled={busy} />
      <Button type="submit" block loading={busy} disabled={off || !proof.trim() || !goodLength(next)}>
        Simpan password baru
      </Button>
      {note}
    </form>
  );
}
