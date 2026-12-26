"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Button, Switch } from "@/components/ui";
import { BOTS } from "@/components/ui/base";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { usersApi, type GrantedBot, type ManagedUser } from "@/lib/api/auth";
import { useAdmin } from "@/lib/session";
import { goodLength, RULE } from "./akun-screen";
import { Screen, useTask, when } from "./frame";

const KEY = ["akun", "pengguna"];
const GRANTED: GrantedBot[] = ["mm_hunter", "trend_runner"];

/** Password acak 16 karakter, tanpa huruf yang mudah tertukar saat diketik ulang. */
const LETTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789";
export function randomPassword(): string {
  const out: string[] = [];
  /* Nilai di atas kelipatan terakhir dibuang supaya setiap huruf berpeluang sama. */
  const limit = 256 - (256 % LETTERS.length);
  while (out.length < 16) for (const n of crypto.getRandomValues(new Uint8Array(32))) if (n < limit) out.push(LETTERS[n % LETTERS.length]!);
  return out.slice(0, 16).join("");
}

export function UsersScreen() {
  const admin = useAdmin();
  const router = useRouter();
  useEffect(() => {
    if (!admin) router.replace("/");
  }, [admin, router]);
  return admin ? <Users /> : null;
}

function Users() {
  const list = useQuery({ queryKey: KEY, queryFn: ({ signal }) => usersApi.list(signal) });
  return (
    <Screen title="Pengguna">
      <Load name="Pengguna" as="cards" of={list}>
        {(list.data ?? []).map((u) => (
          <User key={u.id} user={u} />
        ))}
      </Load>
      <Create />
    </Screen>
  );
}

function Bots({ value, disabled, onChange }: { value: GrantedBot[]; disabled: boolean; onChange: (v: GrantedBot[]) => void }) {
  return (
    <div role="group" aria-label="Bot yang diizinkan">
      {GRANTED.map((b) => (
        <Switch
          key={b}
          label={BOTS[b].name}
          checked={value.includes(b)}
          disabled={disabled}
          onChange={(on) => onChange(GRANTED.filter((x) => (x === b ? on : value.includes(x))))}
        />
      ))}
    </div>
  );
}

function NewPassword({ value, onChange, disabled }: { value: string; onChange: (v: string) => void; disabled: boolean }) {
  return (
    <>
      <TextField
        label="Password"
        hint={`${RULE} Tampil supaya bisa Anda sampaikan kepada pemiliknya.`}
        autoComplete="off"
        autoCapitalize="none"
        spellCheck={false}
        value={value}
        onChange={onChange}
        disabled={disabled}
      />
      <Button variant="ghost" icon="refresh" disabled={disabled} onClick={() => onChange(randomPassword())}>
        Buat password acak
      </Button>
    </>
  );
}

function User({ user: u }: { user: ManagedUser }) {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask();
  const [open, setOpen] = useState<"password" | "nonaktif" | null>(null);
  const [password, setPassword] = useState("");
  const change = (body: Parameters<typeof usersApi.update>[1], done: string) =>
    run(async () => {
      try {
        await usersApi.update(u.id, body);
      } finally {
        await client.invalidateQueries({ queryKey: KEY });
      }
    }, done);
  const seen = u.lastSeenAt ? `Terakhir aktif ${when(u.lastSeenAt)}` : "Tidak ada perangkat yang sedang masuk";
  return (
    <section className="nx-card" aria-label={u.name}>
      <header className="nx-row">
        <div className="nx-grow" style={{ display: "grid", gap: 2, minWidth: 0 }}>
          <h2 className="heading ly-break">{u.name}</h2>
          <span className="body nx-muted ly-break">{u.email}</span>
          <span className="caption nx-muted">{seen}</span>
        </div>
        <span className={`nx-pill ${u.active ? "nx-pill-idle" : "nx-pill-warn"}`} style={{ flex: "none" }}>
          {u.role === "admin" ? "Admin" : u.active ? "Aktif" : "Nonaktif"}
        </span>
      </header>
      {u.role === "admin" ? (
        <p className="caption nx-muted">Semua bot dan fitur AI. Password admin direset lewat perintah di server.</p>
      ) : (
        <>
          <Bots value={u.bots} disabled={off} onChange={(bots) => void change({ bots }, "Izin bot tersimpan.")} />
          {open === "password" ? (
            <form
              style={{ display: "grid", gap: 12 }}
              aria-label={`Password baru untuk ${u.name}`}
              onSubmit={(e) => {
                e.preventDefault();
                void run(() => usersApi.resetPassword(u.id, password), "Password diganti. Semua perangkatnya sudah dikeluarkan.").then(
                  (ok) => ok && setOpen(null),
                );
              }}
            >
              <NewPassword value={password} onChange={setPassword} disabled={busy} />
              <Button type="submit" block loading={busy} disabled={off || !goodLength(password)}>
                Simpan password baru
              </Button>
              <Button variant="neutral" block onClick={() => setOpen(null)}>
                Batal
              </Button>
            </form>
          ) : open === "nonaktif" ? (
            <div style={{ display: "grid", gap: 12 }}>
              <p className="body">
                {u.name} langsung keluar dari semua perangkat dan tidak bisa masuk lagi. Posisi yang terbuka tidak ditutup.
              </p>
              <Button
                variant="danger"
                block
                loading={busy}
                disabled={off}
                onClick={() => void change({ active: false }, `${u.name} dinonaktifkan.`).then((ok) => ok && setOpen(null))}
              >
                Nonaktifkan {u.name}
              </Button>
              <Button variant="neutral" block onClick={() => setOpen(null)}>
                Batal
              </Button>
            </div>
          ) : (
            <div className="ly-two">
              <Button
                variant="neutral"
                disabled={off}
                onClick={() => {
                  setPassword("");
                  setOpen("password");
                }}
              >
                Reset password
              </Button>
              {u.active ? (
                <Button variant="neutral" disabled={off} onClick={() => setOpen("nonaktif")}>
                  Nonaktifkan
                </Button>
              ) : (
                <Button disabled={off} onClick={() => void change({ active: true }, `${u.name} aktif lagi.`)}>
                  Aktifkan
                </Button>
              )}
            </div>
          )}
        </>
      )}
      {note}
    </section>
  );
}

const EMPTY = { name: "", email: "", password: "", bots: [] as GrantedBot[] };
function Create() {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask();
  const [v, set] = useState(EMPTY);
  const save = async () => {
    const made = run(() => usersApi.create(v), `Akun untuk ${v.email.trim()} dibuat. Sampaikan email dan passwordnya.`);
    const ok = await made;
    void client.invalidateQueries({ queryKey: KEY });
    /* Password tetap tampil sampai akun berikutnya diisi, karena harus disampaikan. */
    if (ok) set({ ...EMPTY, password: v.password });
  };
  return (
    <form
      className="nx-card"
      aria-label="Tambah pengguna"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <h2 className="heading">Tambah pengguna</h2>
      <TextField label="Nama" autoComplete="off" value={v.name} onChange={(name) => set({ ...v, name })} disabled={busy} maxLength={80} />
      <TextField
        label="Email"
        type="email"
        autoComplete="off"
        autoCapitalize="none"
        value={v.email}
        onChange={(email) => set({ ...v, email })}
        disabled={busy}
      />
      <NewPassword value={v.password} onChange={(password) => set({ ...v, password })} disabled={busy} />
      <Bots value={v.bots} disabled={off} onChange={(bots) => set({ ...v, bots })} />
      <Button type="submit" block loading={busy} disabled={off || !v.email.trim() || !goodLength(v.password)}>
        Buat akun
      </Button>
      {note}
    </form>
  );
}
