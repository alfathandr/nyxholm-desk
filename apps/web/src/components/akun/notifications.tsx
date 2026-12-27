"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { Button, Switch } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { connectionReason, notifyApi, type NoticeKind, type NotifyConfig, type NotifySettings } from "@/lib/api/connections";
import { useAdmin } from "@/lib/session";
import { useTask } from "./frame";

const KEY = ["akun", "notifikasi"];
const KINDS: Record<NoticeKind, string> = {
  execution: "Posisi dibuka dan ditutup",
  ratchet: "Perubahan Stop Loss dan Take Profit",
  audit_cooldown: "Jeda bot setelah rugi",
  system_health: "Order ditolak dan gangguan sistem",
  alarm: "Alarm harga dan peringatan margin",
  daily_report: "Laporan harian AI Autopilot",
};

/** Nomor WhatsApp milik pengguna ini sendiri. Notifikasi akunnya tidak dikirim ke orang lain. */
export function Notifications() {
  const q = useQuery({ queryKey: KEY, queryFn: ({ signal }) => notifyApi.get(signal) });
  return (
    <section className="nx-card" aria-label="Notifikasi WhatsApp">
      <h2 className="heading">Notifikasi WhatsApp</h2>
      <Load name="Notifikasi" as="lines" of={q}>
        {q.data ? <Form key={q.data.config.updatedAt} data={q.data} /> : null}
      </Load>
    </section>
  );
}

const digits = (v: string) => v.replace(/\D/g, "");

function Form({ data }: { data: NotifyConfig }) {
  const client = useQueryClient();
  const admin = useAdmin();
  const { run, busy, off, note } = useTask(connectionReason);
  const { config } = data;
  const [v, set] = useState<NotifySettings>({
    enabled: config.enabled,
    number: config.number && `+${config.number}`,
    categories: config.categories,
  });
  const dirty =
    v.enabled !== config.enabled || digits(v.number) !== config.number || v.categories.length !== config.categories.length || v.categories.some((c) => !config.categories.includes(c));
  const save = () =>
    run(async () => {
      const saved = await notifyApi.save(v);
      set({ enabled: saved.config.enabled, number: saved.config.number && `+${saved.config.number}`, categories: saved.config.categories });
      /* updatedAt lama dipertahankan supaya formulir dan pesannya tidak dibuat ulang. */
      client.setQueryData<NotifyConfig>(KEY, { ...saved, config: { ...saved.config, updatedAt: config.updatedAt } });
    }, "Pengaturan notifikasi tersimpan.");
  return (
    <form
      className="nx-form"
      aria-label="Pengaturan notifikasi"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      {data.ready ? null : (
        <p className="caption nx-muted">
          {admin ? (
            <>
              Belum ada sesi WhatsApp untuk mengirim. Atur di <Link href="/koneksi">Koneksi</Link>.
            </>
          ) : (
            "Pengiriman WhatsApp belum disiapkan admin. Pengaturan Anda tetap tersimpan."
          )}
        </p>
      )}
      <Switch
        label="Kirim notifikasi ke WhatsApp"
        hint="Hanya untuk akun Exness Anda sendiri."
        checked={v.enabled}
        disabled={busy}
        onChange={(enabled) => set({ ...v, enabled })}
      />
      <TextField
        label="Nomor WhatsApp Anda"
        type="tel"
        autoComplete="tel"
        value={v.number}
        onChange={(number) => set({ ...v, number })}
        disabled={busy}
        maxLength={24}
        placeholder="0812 3456 7890"
      />
      <div role="group" aria-label="Jenis notifikasi">
        {data.available.map((k) => (
          <Switch
            key={k}
            label={KINDS[k] ?? k}
            checked={v.categories.includes(k)}
            disabled={busy || !v.enabled}
            onChange={(on) => set({ ...v, categories: data.available.filter((x) => (x === k ? on : v.categories.includes(x))) })}
          />
        ))}
      </div>
      <Button type="submit" block loading={busy} disabled={off || !dirty || (v.enabled && !digits(v.number))}>
        Simpan notifikasi
      </Button>
      <Button
        variant="neutral"
        block
        disabled={off || dirty || !config.number || !data.ready}
        onClick={() => void run(notifyApi.test, `Pesan uji dikirim ke +${config.number}.`)}
      >
        Kirim pesan uji
      </Button>
      {note}
    </form>
  );
}
