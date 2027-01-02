"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { Button, Switch } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { connectionReason, notifyApi, type NoticeKind, type NotifyConfig } from "@/lib/api/connections";
import { useAccounts } from "@/lib/desk/data";
import { useAdmin } from "@/lib/session";
import { useTask } from "./frame";

const MAX_NUMBERS = 10;
const keyFor = (accountId: string) => ["akun", "notifikasi", accountId || "default"];
const KINDS: Record<NoticeKind, string> = {
  execution: "Posisi dibuka dan ditutup",
  ratchet: "Perubahan Stop Loss dan Take Profit",
  audit_cooldown: "Jeda bot setelah rugi",
  system_health: "Order ditolak dan gangguan sistem",
  alarm: "Alarm harga dan peringatan margin",
  daily_report: "Laporan harian AI Autopilot",
};

const digits = (v: string) => v.replace(/\D/g, "");
const normalizeLocal = (v: string) => {
  const d = digits(v);
  if (d.startsWith("620") && d.length >= 11) return "62" + d.slice(3);
  if (d.startsWith("0") && d.length >= 8 && d.length <= 15) return "62" + d.slice(1);
  return d;
};
const formatDisplay = (n: string) => {
  const d = digits(n);
  return d ? `+${d}` : n;
};

/** Pengaturan nomor WhatsApp per akun Exness. Satu akun Exness bisa dihubungkan ke lebih dari satu nomor. */
export function Notifications() {
  const accountsQ = useAccounts();
  const accounts = accountsQ.data?.accounts ?? [];
  const defaultId = accounts.find((a) => a.isActive)?.id ?? accounts[0]?.id ?? "";
  const [selectedId, setSelectedId] = useState("");
  const effectiveId = selectedId && accounts.some((a) => a.id === selectedId) ? selectedId : defaultId;
  const q = useQuery({
    queryKey: keyFor(effectiveId),
    queryFn: ({ signal }) => notifyApi.get(effectiveId, signal),
    enabled: !accountsQ.isLoading,
  });

  return (
    <section className="nx-card" aria-label="Notifikasi WhatsApp">
      <h2 className="heading">Notifikasi WhatsApp</h2>
      <p className="caption nx-muted">
        Pengaturan nomor WhatsApp berlaku per akun Exness yang dipilih. Satu akun Exness bisa dihubungkan ke lebih dari satu nomor.
      </p>
      {accounts.length > 0 ? (
        <div className="nx-field" style={{ display: "grid", gap: 6 }}>
          <label htmlFor="wa-account-select" className="caption nx-muted">
            Akun Exness
          </label>
          <select
            id="wa-account-select"
            className="nx-input"
            value={effectiveId}
            onChange={(e) => setSelectedId(e.target.value)}
            style={{ minHeight: 44 }}
          >
            {accounts.map((a) => (
              <option key={a.id} value={a.id}>
                {a.alias} ({a.mode === "demo" ? "Demo" : "Real"}){a.isActive ? " - Layar aktif" : ""}
              </option>
            ))}
          </select>
        </div>
      ) : (
        <p className="caption nx-muted">Tambahkan akun Exness terlebih dahulu agar pengaturan WhatsApp tersimpan per akun.</p>
      )}
      <Load name="Notifikasi" as="lines" of={q}>
        {q.data ? (
          <Form
            key={`${effectiveId}:${q.data.config.updatedAt}`}
            accountId={effectiveId}
            data={q.data}
          />
        ) : null}
      </Load>
    </section>
  );
}

function sameList(a: string[], b: string[]) {
  return a.length === b.length && a.every((x, i) => x === b[i]);
}

function Form({ accountId, data }: { accountId: string; data: NotifyConfig }) {
  const client = useQueryClient();
  const admin = useAdmin();
  const { run, busy, off, note } = useTask(connectionReason);
  const { config } = data;
  const savedNums = config.numbers && config.numbers.length > 0 ? config.numbers : config.number ? [config.number] : [];

  const [enabled, setEnabled] = useState(config.enabled);
  const [numbers, setNumbers] = useState<string[]>(savedNums);
  const [draft, setDraft] = useState("");
  const [categories, setCategories] = useState<NoticeKind[]>(config.categories);
  const [draftError, setDraftError] = useState("");

  const dirty =
    enabled !== config.enabled ||
    !sameList(numbers, savedNums) ||
    categories.length !== config.categories.length ||
    categories.some((c) => !config.categories.includes(c));

  const addNumber = () => {
    setDraftError("");
    const norm = normalizeLocal(draft);
    if (norm.length < 8 || norm.length > 15) {
      setDraftError("Nomor harus berisi 8 sampai 15 digit. Contoh: 081234567890.");
      return;
    }
    if (numbers.includes(norm)) {
      setDraftError("Nomor ini sudah ada di daftar.");
      return;
    }
    if (numbers.length >= MAX_NUMBERS) {
      setDraftError(`Maksimal ${MAX_NUMBERS} nomor WhatsApp per akun Exness.`);
      return;
    }
    setNumbers([...numbers, norm]);
    setDraft("");
  };

  const removeNumber = (num: string) => {
    setNumbers(numbers.filter((n) => n !== num));
  };

  const save = () =>
    run(async () => {
      const pending = draft.trim() ? normalizeLocal(draft) : "";
      const nextNums = pending && pending.length >= 8 && pending.length <= 15 && !numbers.includes(pending)
        ? [...numbers, pending]
        : numbers;
      const saved = await notifyApi.save({
        accountId: accountId || undefined,
        enabled,
        numbers: nextNums,
        number: nextNums[0] ?? "",
        categories,
      });
      const returned = saved.config.numbers && saved.config.numbers.length > 0
        ? saved.config.numbers
        : saved.config.number
          ? [saved.config.number]
          : [];
      setEnabled(saved.config.enabled);
      setNumbers(returned);
      setDraft("");
      setDraftError("");
      setCategories(saved.config.categories);
      client.setQueryData<NotifyConfig>(keyFor(accountId), {
        ...saved,
        config: { ...saved.config, updatedAt: config.updatedAt },
      });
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
        hint="Notifikasi dikirim ke semua nomor pada akun Exness ini."
        checked={enabled}
        disabled={busy}
        onChange={setEnabled}
      />

      <div style={{ display: "grid", gap: 8 }}>
        <span className="label">Daftar nomor WhatsApp ({numbers.length}/{MAX_NUMBERS})</span>
        {numbers.length === 0 ? (
          <p className="caption nx-muted">Belum ada nomor yang ditambahkan.</p>
        ) : (
          <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 6 }}>
            {numbers.map((num) => (
              <li
                key={num}
                className="nx-row"
                style={{
                  justifyContent: "space-between",
                  alignItems: "center",
                  padding: "8px 12px",
                  borderRadius: 10,
                  background: "var(--surface-sunken, rgba(255,255,255,0.04))",
                }}
              >
                <span className="body nx-num">{formatDisplay(num)}</span>
                <Button
                  type="button"
                  variant="neutral"
                  disabled={busy}
                  onClick={() => removeNumber(num)}
                >
                  Hapus
                </Button>
              </li>
            ))}
          </ul>
        )}
        <div className="nx-row" style={{ gap: 8, alignItems: "end", flexWrap: "wrap" }}>
          <div style={{ flex: "1 1 180px", minWidth: 0 }}>
            <TextField
              label="Tambah nomor WhatsApp"
              type="tel"
              autoComplete="tel"
              value={draft}
              onChange={(val) => {
                setDraft(val);
                if (draftError) setDraftError("");
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  addNumber();
                }
              }}
              disabled={busy || numbers.length >= MAX_NUMBERS}
              maxLength={24}
              placeholder="Contoh: 081234567890"
            />
          </div>
          <Button
            type="button"
            variant="neutral"
            disabled={busy || !draft.trim() || numbers.length >= MAX_NUMBERS}
            onClick={addNumber}
          >
            Tambah nomor
          </Button>
        </div>
        {draftError ? <p className="caption nx-down" role="alert">{draftError}</p> : null}
      </div>

      <div role="group" aria-label="Jenis notifikasi">
        {data.available.map((k) => (
          <Switch
            key={k}
            label={KINDS[k] ?? k}
            checked={categories.includes(k)}
            disabled={busy || !enabled}
            onChange={(on) => setCategories(data.available.filter((x) => (x === k ? on : categories.includes(x))))}
          />
        ))}
      </div>
      <Button type="submit" block loading={busy} disabled={off || (!dirty && !draft.trim()) || (enabled && numbers.length === 0 && !draft.trim())}>
        Simpan notifikasi
      </Button>
      <Button
        type="button"
        variant="neutral"
        block
        disabled={off || dirty || savedNums.length === 0 || !data.ready}
        onClick={() =>
          void run(
            () => notifyApi.test(accountId || undefined),
            `Pesan uji dikirim ke ${savedNums.length} nomor.`,
          )
        }
      >
        Kirim pesan uji
      </Button>
      {note}
    </form>
  );
}
