"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, ModeTag, Segmented } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { accountsApi } from "@/lib/api/accounts";
import { ApiError, NoAnswerError } from "@/lib/api/http";
import type { ExnessAccount, ExnessMode } from "@/lib/api/types/accounts";
import { useAccounts } from "@/lib/desk/data";
import { keys } from "@/lib/desk/keys";
import { renew, useAdmin, useSession } from "@/lib/session";
import { useTask } from "./frame";

/** Akun baru mengubah semua data di layar, dan akun pertama membuka aplikasinya. */
function useRefresh() {
  const client = useQueryClient();
  const { user } = useSession();
  return async (left: number) => {
    if (left > 0 === user?.tradingReady) await client.invalidateQueries();
    else {
      await client.invalidateQueries({ queryKey: keys.accounts });
      await renew();
    }
  };
}

const Seen = () =>
  useAdmin() ? null : (
    <p className="caption nx-muted">Admin bisa melihat saldo, posisi, dan riwayat akun ini, tetapi tidak bisa mengirim order.</p>
  );

/** Semua akun Exness milik pengguna ini, lalu formulir untuk menambahnya. */
export function ExnessAccounts() {
  const list = useAccounts();
  const accounts = list.data?.accounts ?? [];
  return (
    <>
      {accounts.length || list.data === undefined ? (
        <section className="nx-card" aria-label="Akun Exness">
          <h2 className="heading">Akun Exness</h2>
          <Load name="Akun Exness" as="lines" of={list}>
            {accounts.map((a) => (
              <Row key={a.id} account={a} count={accounts.length} />
            ))}
          </Load>
          <Seen />
        </section>
      ) : null}
      {list.data ? <AddAccount first={!accounts.length} /> : null}
    </>
  );
}

function Row({ account: a, count }: { account: ExnessAccount; count: number }) {
  const refresh = useRefresh();
  const { run, busy, off, note } = useTask();
  const [open, setOpen] = useState<"pakai" | "kunci" | "hapus" | null>(null);
  const [key, setKey] = useState("");
  const [secret, setSecret] = useState("");
  const close = () => setOpen(null);
  const act = (task: () => Promise<unknown>, done: string, left = count) =>
    void run(() => task().finally(() => refresh(left)), done).then((ok) => ok && close());
  const test = async () => {
    const r = await accountsApi.test(a.id);
    if (!r.ok) throw new ApiError(r.message, 422);
  };
  const state = a.lastTestStatus === "ok" ? "Koneksi berhasil" : a.lastTestStatus ? a.lastTestMessage || "Koneksi gagal" : "Koneksi belum diperiksa";
  const confirm = (body: string, label: string, danger: boolean, go: () => void) => (
    <>
      <p className="body">{body}</p>
      <Button variant={danger ? "danger" : "primary"} block loading={busy} disabled={off} onClick={go}>
        {label}
      </Button>
      <Button variant="neutral" block onClick={close}>
        Batal
      </Button>
    </>
  );
  return (
    <div className="ly-row" role="group" aria-label={a.alias} style={{ display: "grid", gap: 12 }}>
      <div className="nx-row">
        <div className="nx-grow" style={{ display: "grid", gap: 2, minWidth: 0 }}>
          <span className="label ly-break">{a.alias}</span>
          <span className="caption nx-muted nx-num">
            {[a.accountIdMasked, a.currency, a.leverage ? `1:${a.leverage}` : ""].filter(Boolean).join(" · ")}
          </span>
          <span className={`caption ly-break ${a.lastTestStatus && a.lastTestStatus !== "ok" ? "nx-down" : "nx-muted"}`}>{state}</span>
        </div>
        <ModeTag mode={a.mode === "demo" ? "demo" : "live"} />
        {a.isActive ? (
          <span className="nx-pill nx-pill-up" style={{ flex: "none" }}>
            Dipakai
          </span>
        ) : a.runningBots && a.runningBots > 0 ? (
          <span className="nx-pill nx-pill-up" style={{ flex: "none" }}>
            {a.runningBots} bot aktif di latar belakang
          </span>
        ) : a.enabled && a.engineState === "running" ? (
          <span className="nx-pill" style={{ flex: "none" }}>
            Berjalan di latar belakang
          </span>
        ) : null}
      </div>
      {open === "pakai" ? (
        confirm(
          "Layar berpindah ke akun ini. Bot yang aktif di akun Exness lain tetap berjalan di latar belakang.",
          `Pakai ${a.alias}`,
          a.mode !== "demo",
          () => act(() => accountsApi.activate(a.id, crypto.randomUUID()), `${a.alias} sekarang dipakai.`),
        )
      ) : open === "hapus" ? (
        confirm(
          "Bot di akun ini akan berhenti. Posisi yang terbuka tidak ditutup. Riwayatnya muncul lagi bila nomor akun ini ditambahkan kembali.",
          `Hapus ${a.alias}`,
          true,
          () => act(() => accountsApi.remove(a.id), "Akun dihapus.", count - 1),
        )
      ) : open === "kunci" ? (
        <form
          style={{ display: "grid", gap: 12 }}
          aria-label={`API key baru untuk ${a.alias}`}
          onSubmit={(e) => {
            e.preventDefault();
            act(() => accountsApi.setKey(a, key, secret).then(test), "API key diganti, koneksi berhasil.");
          }}
        >
          <Keys value={{ apiKey: key, apiSecret: secret }} set={(v) => (setKey(v.apiKey), setSecret(v.apiSecret))} disabled={busy} />
          <Button type="submit" block loading={busy} disabled={off || !key.trim() || !secret.trim()}>
            Simpan API key
          </Button>
          <Button variant="neutral" block onClick={close}>
            Batal
          </Button>
        </form>
      ) : (
        <div className="ly-two">
          {a.isActive ? null : (
            <Button disabled={off} onClick={() => setOpen("pakai")}>
              Pakai akun ini
            </Button>
          )}
          <Button variant="neutral" loading={busy} disabled={off} onClick={() => act(test, "Koneksi berhasil.")}>
            Tes koneksi
          </Button>
          <Button
            variant="neutral"
            disabled={off}
            onClick={() => {
              setKey("");
              setSecret("");
              setOpen("kunci");
            }}
          >
            Ganti API key
          </Button>
          <Button variant="neutral" disabled={off} onClick={() => setOpen("hapus")}>
            Hapus
          </Button>
        </div>
      )}
      {note}
    </div>
  );
}

interface KeyPair {
  apiKey: string;
  apiSecret: string;
}
function Keys({ value, set, disabled }: { value: KeyPair; set: (v: KeyPair) => void; disabled: boolean }) {
  const rest = { type: "password", autoComplete: "off", autoCapitalize: "none", spellCheck: false, disabled } as const;
  return (
    <>
      <TextField label="API key" what="API key" {...rest} value={value.apiKey} onChange={(apiKey) => set({ ...value, apiKey })} />
      <TextField
        label="API secret"
        what="API secret"
        hint="Disimpan terenkripsi. Setelah disimpan tidak bisa dilihat lagi oleh siapa pun, termasuk admin."
        {...rest}
        value={value.apiSecret}
        onChange={(apiSecret) => set({ ...value, apiSecret })}
      />
    </>
  );
}

const EMPTY = { alias: "", accountId: "", mode: "demo" as ExnessMode, apiKey: "", apiSecret: "" };
const MODES = [
  { value: "demo", label: "Demo" },
  { value: "real", label: "Real" },
] as const;

/** Menyimpan, memeriksa, lalu memakai akun itu. Akun yang ditolak Exness tidak ditinggalkan di server. */
export function AddAccount({ first }: { first: boolean }) {
  const refresh = useRefresh();
  const { run, busy, off, note } = useTask();
  const [open, setOpen] = useState(first);
  const [v, set] = useState(EMPTY);
  const digits = v.accountId.replace(/[\s-]/g, "");
  const ready = /^\d{3,20}$/.test(digits) && !!v.apiKey.trim() && !!v.apiSecret.trim();
  const connect = async () => {
    const made = await accountsApi.create({ ...v, alias: v.alias.trim() || `Exness ${digits.slice(-4)}`, accountId: digits });
    try {
      const r = await accountsApi.test(made.id);
      if (!r.ok) throw new ApiError(r.message, 422);
      await accountsApi.activate(made.id, crypto.randomUUID());
    } catch (e) {
      /* Tanpa jawaban, akun itu mungkin sudah dipakai. Akunnya dibiarkan dan tampil di daftar. */
      if (!(e instanceof NoAnswerError) || e.code === "trading_engine_rejected") await accountsApi.remove(made.id).catch(() => undefined);
      await refresh(first ? 0 : 1);
      throw e;
    }
    set(EMPTY);
    await refresh(1);
  };
  if (!open)
    return (
      <Button variant="neutral" icon="plus" block onClick={() => setOpen(true)}>
        Tambah akun Exness
      </Button>
    );
  return (
    <form
      className="nx-card"
      aria-label="Tambah akun Exness"
      onSubmit={(e) => {
        e.preventDefault();
        void run(connect, "Akun terhubung.");
      }}
    >
      <h2 className="heading">{first ? "Hubungkan akun Exness" : "Tambah akun Exness"}</h2>
      <p className="body nx-muted">
        Buat API key di Exness untuk akun trading Anda, lalu isi di sini. Satu nomor akun hanya bisa dipakai satu pengguna.
      </p>
      <Segmented
        label="Jenis akun"
        options={[...MODES]}
        value={v.mode}
        onChange={(mode) => set({ ...v, mode: mode as ExnessMode })}
        disabled={busy}
      />
      {v.mode === "real" ? <p className="caption nx-down">Akun real memakai uang sungguhan.</p> : null}
      <TextField
        label="Nomor akun"
        inputMode="numeric"
        autoComplete="off"
        value={v.accountId}
        onChange={(accountId) => set({ ...v, accountId })}
        disabled={busy}
        maxLength={30}
      />
      <TextField
        label="Nama tampilan"
        hint="Boleh dikosongkan."
        autoComplete="off"
        value={v.alias}
        onChange={(alias) => set({ ...v, alias })}
        disabled={busy}
        maxLength={60}
      />
      <Keys value={v} set={(k) => set({ ...v, ...k })} disabled={busy} />
      <Button type="submit" block loading={busy} disabled={off || !ready}>
        Hubungkan
      </Button>
      {busy ? (
        <p role="status" className="caption nx-muted">
          Memeriksa akun ke Exness. Akun pertama butuh beberapa detik lebih lama.
        </p>
      ) : (
        note
      )}
      {first ? <Seen /> : null}
    </form>
  );
}
