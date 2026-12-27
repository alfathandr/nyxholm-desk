"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, Segmented } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { CardHead, Load } from "@/components/layar/parts";
import { tradingApi } from "@/lib/api/trading";
import type { ExnessAccountInfo } from "@/lib/api/types/trading";
import { explain } from "@/lib/desk/reasons";
import { useAccounts } from "@/lib/desk/data";
import { keys } from "@/lib/desk/keys";
import { price } from "@/lib/format";
import { useTask } from "./frame";

const show = (v: string | number | null | undefined, unit = "") => (v === null || v === undefined || v === "" ? null : `${v}${unit}`);

/** Leverage, tipe eksekusi, dan deposit demo di Exness untuk akun yang sedang dipakai. */
export function ExnessSettings() {
  const [open, setOpen] = useState(false);
  const used = useAccounts().data?.accounts.some((a) => a.isActive);
  if (!used) return null;
  if (!open)
    return (
      <Button variant="neutral" block onClick={() => setOpen(true)}>
        Pengaturan akun Exness
      </Button>
    );
  return <Settings onClose={() => setOpen(false)} />;
}

function Settings({ onClose }: { onClose: () => void }) {
  const info = useQuery({ queryKey: keys.exnessAccount, queryFn: ({ signal }) => tradingApi.exnessAccount(signal) });
  return (
    <section className="nx-card" aria-label="Pengaturan akun Exness">
      <CardHead title="Pengaturan akun Exness" close={onClose} label="Tutup pengaturan akun Exness" />
      <Load name="Pengaturan akun Exness" as="lines" of={info}>
        {info.data ? <Form key={info.data.accountName ?? ""} info={info.data} /> : null}
      </Load>
    </section>
  );
}

function Form({ info }: { info: ExnessAccountInfo }) {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask((e) => explain(e));
  const [leverage, setLeverage] = useState("");
  const [amount, setAmount] = useState("");
  const after = () => client.invalidateQueries();
  const mode = info.executionMode?.toUpperCase();
  const lever = Number(leverage);
  const money = amount.trim().replace(",", ".");
  const facts: [string, string | null][] = [
    ["Jenis akun", show(info.accountType)],
    ["Nama akun", show(info.accountName)],
    ["Mata uang", show(info.currency)],
    ["Leverage", info.leverage === null ? null : `1:${info.leverage}`],
    ["Margin call", show(info.marginCallLevel, "%")],
    ["Stop out", show(info.stopOutLevel, "%")],
  ];
  const limits = info.requestLimits.filter((l) => l.operation && l.limit && l.windowSeconds);
  return (
    <>
      <dl className="nx-facts">
        {facts.map(([k, v]) =>
          v === null ? null : (
            <div key={k}>
              <dt className="nx-muted">{k}</dt>
              <dd className="nx-num ly-break">{v}</dd>
            </div>
          ),
        )}
      </dl>
      <form
        className="nx-form"
        aria-label="Leverage"
        onSubmit={(e) => {
          e.preventDefault();
          void run(() => tradingApi.setLeverage(lever, crypto.randomUUID()).finally(after), `Leverage menjadi 1:${lever}.`).then(
            (ok) => ok && setLeverage(""),
          );
        }}
      >
        <TextField
          label="Leverage baru"
          hint="Mengubah margin semua posisi yang terbuka. Leverage lebih kecil butuh margin lebih besar."
          inputMode="numeric"
          autoComplete="off"
          placeholder={show(info.leverage) ?? ""}
          maxLength={6}
          value={leverage}
          onChange={setLeverage}
          disabled={busy}
        />
        <Button type="submit" variant="neutral" block disabled={off || !/^[1-9]\d*$/.test(leverage)}>
          Simpan leverage
        </Button>
      </form>
      {mode === "INSTANT" || mode === "MARKET" ? (
        <div className="nx-form">
          <Segmented
            label="Tipe eksekusi"
            options={[
              { value: "MARKET", label: "Market" },
              { value: "INSTANT", label: "Instant" },
            ]}
            value={mode}
            onChange={(v) =>
              void run(() => tradingApi.setExecutionType(v, crypto.randomUUID()).finally(after), `Tipe eksekusi menjadi ${v === "MARKET" ? "Market" : "Instant"}.`)
            }
            disabled={off}
          />
          <p className="caption nx-muted">Market selalu terisi di harga terbaru. Instant bisa ditolak bila harganya sudah berubah.</p>
        </div>
      ) : null}
      {info.isDemo ? (
        <form
          className="nx-form"
          aria-label="Deposit demo"
          onSubmit={(e) => {
            e.preventDefault();
            void run(() => tradingApi.deposit(money, crypto.randomUUID()).finally(after), `Deposit demo ${price(money, 2)} dikirim ke Exness.`).then(
              (ok) => ok && setAmount(""),
            );
          }}
        >
          <TextField
            label={`Deposit demo${info.currency ? ` (${info.currency})` : ""}`}
            inputMode="decimal"
            autoComplete="off"
            maxLength={20}
            value={amount}
            onChange={setAmount}
            disabled={busy}
          />
          <Button type="submit" variant="neutral" block disabled={off || !/^\d{1,15}(\.\d{1,2})?$/.test(money) || !Number(money)}>
            Tambah saldo demo
          </Button>
        </form>
      ) : null}
      {limits.length ? (
        <details>
          <summary className="label ly-summary">Batas permintaan dari Exness</summary>
          <dl className="nx-facts">
            {limits.map((l) => (
              <div key={l.operation}>
                <dt className="nx-muted ly-break">{l.operation}</dt>
                <dd className="nx-num">
                  {l.limit} per {l.windowSeconds} detik
                </dd>
              </div>
            ))}
          </dl>
        </details>
      ) : null}
      {note}
    </>
  );
}
