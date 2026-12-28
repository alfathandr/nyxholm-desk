"use client";

import { botOf } from "@/components/ui/bot-id";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import { Button, ModeTag, Switch } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { usersApi, type GrantedBot, type ManagedUser, type UserTrading } from "@/lib/api/auth";
import { EMPTY as EMPTY_VALUE, money, price, tone, toNumber } from "@/lib/format";
import { ApiError } from "@/lib/api/http";
import { useAdmin } from "@/lib/session";
import { goodLength, RULE } from "@/lib/password";
import { Screen, useTask, when } from "./frame";

export const KEY = ["akun", "pengguna"];
const GRANTED: GrantedBot[] = ["mm_hunter", "trend_runner", "custom"];

/** Password acak 16 karakter, tanpa huruf yang mudah tertukar saat diketik ulang. */
const LETTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789";
export function randomPassword(): string {
  const out: string[] = [];
  /* Nilai di atas kelipatan terakhir dibuang supaya setiap huruf berpeluang sama. */
  const limit = 256 - (256 % LETTERS.length);
  while (out.length < 16) for (const n of crypto.getRandomValues(new Uint8Array(32))) if (n < limit) out.push(LETTERS[n % LETTERS.length]!);
  return out.slice(0, 16).join("");
}

/** Pengguna biasa dialihkan ke Beranda sebelum ada yang diminta ke server. */
export function AdminOnly({ children }: { children: ReactNode }) {
  const admin = useAdmin();
  const router = useRouter();
  useEffect(() => {
    if (!admin) router.replace("/");
  }, [admin, router]);
  return admin ? children : null;
}
export const UsersScreen = () => (
  <AdminOnly>
    <Users />
  </AdminOnly>
);

function Users() {
  const list = useQuery({ queryKey: KEY, queryFn: ({ signal }) => usersApi.list(signal) });
  const trading = useQuery({
    queryKey: [...KEY, "trading"],
    queryFn: ({ signal }) => usersApi.trading(signal),
    refetchInterval: 15_000,
  });
  const free = trading.data?.serverMemoryAvailableBytes;
  return (
    <Screen title="Pengguna">
      <Load name="Pengguna" as="cards" of={list}>
        {(list.data ?? []).map((u) => (
          <User key={u.id} user={u} trading={trading.data?.items.find((t) => t.userId === u.id)} />
        ))}
        {trading.isError ? (
          <p role="status" className="caption nx-down">
            Saldo dan status engine belum bisa dimuat.
          </p>
        ) : null}
        {free ? <p className="caption nx-muted nx-num">Memori server yang masih tersedia: {memory(free)}.</p> : null}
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
          label={b === "custom" ? "Impor bot sendiri" : botOf(b).name}
          {...(b === "custom" ? { hint: "Bisa mengimpor bot dari JSON. Bila dimatikan, bot impornya ikut berhenti." } : {})}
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

const megabytes = (bytes: number) => `${price(bytes / 1024 ** 2, 0)} MB`;
const memory = (bytes: number) => (bytes < 1024 ** 3 ? megabytes(bytes) : `${price(bytes / 1024 ** 3, 1)} GB`);
const ENGINE: Record<UserTrading["engineState"], string> = {
  running: "Berjalan",
  starting: "Sedang dinyalakan",
  no_memory: "Tidak menyala, memori server tidak cukup",
  unknown: "Belum diketahui",
};

/** Ringkasan akun Exness satu pengguna. Hanya untuk dilihat. */
function Summary({ user: u, trading: t }: { user: ManagedUser; trading: UserTrading | undefined }) {
  if (!t) return u.role === "admin" ? null : <p className="caption nx-muted">Belum ada akun Exness.</p>;
  const cash = (v: string | null, signed: boolean) => (t.currency ? money(v, t.currency, signed) : EMPTY_VALUE);
  const [real, open] = [toNumber(t.realizedPnlToday), toNumber(t.floatingPnl)];
  const today = real === null || open === null ? null : real + open;
  const rows: [string, string, string?][] = [
    ["Saldo", cash(t.balance, false)],
    ["Ekuitas", cash(t.equity, false)],
    ["PnL hari ini", t.currency ? money(today, t.currency, true) : EMPTY_VALUE, `nx-${tone(today)}`],
    ["Posisi terbuka", t.openPositionsCount === null ? EMPTY_VALUE : String(t.openPositionsCount)],
  ];
  return (
    <>
      <div className="nx-row">
        <span className="label nx-grow ly-break">{t.accountAlias || "Tidak ada akun yang dipakai"}</span>
        {t.accountMode ? <ModeTag mode={t.accountMode === "demo" ? "demo" : "live"} /> : null}
      </div>
      <dl className="nx-stats">
        {rows.map(([label, value, color]) => (
          <div key={label}>
            <dt className="caption nx-muted">{label}</dt>
            <dd className={cx("num-md nx-num", color)}>{value}</dd>
          </div>
        ))}
      </dl>
      <p className={cx("caption nx-num", t.engineState === "no_memory" ? "nx-down" : "nx-muted")}>
        Engine: {ENGINE[t.engineState]}
        {t.engineState === "running" && t.engineMemoryBytes ? `, ${megabytes(t.engineMemoryBytes)}` : ""}
        {t.engineRestarts ? `, menyala ulang ${t.engineRestarts} kali` : ""}
      </p>
      {!u.active && t.openPositionsCount ? (
        <p role="status" className="label nx-down">
          Pengguna ini nonaktif, tetapi masih punya {t.openPositionsCount} posisi terbuka.
        </p>
      ) : null}
      {u.role === "admin" ? null : (
        <Link className="nx-btn nx-btn-neutral nx-block" href={`/pengguna/${encodeURIComponent(u.id)}`}>
          <span>Lihat akun {u.name}</span>
        </Link>
      )}
    </>
  );
}

function User({ user: u, trading }: { user: ManagedUser; trading: UserTrading | undefined }) {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask();
  const [open, setOpen] = useState<"password" | "nonaktif" | "hapus" | null>(null);
  const [password, setPassword] = useState("");
  /** Alasan server menahan penghapusan. Terisi berarti admin sudah melihatnya. */
  const [left, setLeft] = useState<string | null>(null);
  const remove = () =>
    run(async () => {
      try {
        await usersApi.remove(u.id, left !== null);
      } catch (e) {
        if (e instanceof ApiError && e.code === "user_has_positions") setLeft(e.message);
        throw e;
      }
      await client.invalidateQueries({ queryKey: KEY });
    }, `${u.name} dihapus.`);
  const change = (body: Parameters<typeof usersApi.update>[1], done: string) =>
    run(async () => {
      try {
        await usersApi.update(u.id, body);
      } finally {
        await client.invalidateQueries({ queryKey: KEY });
      }
    }, done);
  const syncableBots = u.bots.filter((b): b is "mm_hunter" | "trend_runner" => b === "mm_hunter" || b === "trend_runner");
  const syncBots = () =>
    run(async () => {
      const res = await usersApi.syncBotConfig(u.id, { botId: "all" });
      if (!res.ok && res.failedCount > 0) {
        const firstErr = res.results.find((r) => !r.ok)?.error;
        throw new Error(
          firstErr
            ? `Sinkronisasi sebagian gagal (${res.syncedCount} berhasil, ${res.failedCount} gagal): ${firstErr}`
            : `Sinkronisasi sebagian gagal (${res.syncedCount} berhasil, ${res.failedCount} gagal).`,
        );
      }
      await client.invalidateQueries({ queryKey: KEY });
    }, `Setelan bot ${u.name} diperbarui mengikuti akun Anda (risiko pengguna tidak diubah).`);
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
      <Summary user={u} trading={trading} />
      {u.role === "admin" ? (
        <p className="caption nx-muted">Semua bot dan fitur AI. Password admin direset lewat perintah di server.</p>
      ) : (
        <>
          <Bots value={u.bots} disabled={off} onChange={(bots) => void change({ bots }, "Izin bot tersimpan.")} />
          <div style={{ display: "grid", gap: 6 }}>
            <Button
              variant="neutral"
              block
              loading={busy}
              disabled={off || syncableBots.length === 0}
              onClick={() => void syncBots()}
            >
              Update bot
            </Button>
            <p className="caption nx-muted">
              {syncableBots.length === 0
                ? "Aktifkan izin MM Hunter atau Trend Runner terlebih dahulu untuk menyalin setelan."
                : "Menyalin setelan bot Anda (strategi, filter, exit, dan parameter lanjutan) ke akun ini tanpa mengubah risiko pengguna atau status aktif bot."}
            </p>
          </div>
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
                {u.name} langsung keluar dari semua perangkat dan tidak bisa masuk lagi. Bot berhenti membuka posisi baru. Posisi yang terbuka tidak ditutup.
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
          ) : open === "hapus" ? (
            <div style={{ display: "grid", gap: 12 }} role="group" aria-label={`Hapus ${u.name}`}>
              <p className="body">
                Akun, nomor WhatsApp, sambungan Exness, bot, riwayat, dan jurnal {u.name} dihapus dari server dan tidak bisa dikembalikan. Email ini bisa
                dipakai mendaftar lagi.
              </p>
              <p className="body">Posisi dan order di Exness tidak ditutup. Setelah dihapus, bot dan Trailing Stop tidak lagi menjaganya.</p>
              <Button variant="danger" block loading={busy} disabled={off} onClick={() => void remove()}>
                {left ? "Tetap hapus" : `Hapus ${u.name}`}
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
              <Button
                variant="danger"
                icon="trash"
                disabled={off}
                onClick={() => {
                  setLeft(null);
                  setOpen("hapus");
                }}
              >
                Hapus akun
              </Button>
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
