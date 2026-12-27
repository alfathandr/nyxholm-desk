"use client";

import { useState } from "react";
import { Button, Segmented, Stepper, Switch } from "@/components/ui";
import { BOTS } from "@/components/ui/base";
import type { Symbol4 } from "@/components/ui/types";
import type { BotRiskPatch, PythonBotId } from "@/lib/api/types/bots";
import type { TradingRiskLimitsUpdate } from "@/lib/api/types/trading";
import { fixed } from "@/lib/decimal";
import { slotCap, type BotKey } from "@/lib/desk/account";
import { useBusy } from "@/lib/desk/act";
import { specOf, SYMBOLS, usd } from "@/lib/desk/base";
import { useBotRisk, useDesk, useLimits } from "@/lib/desk/data";
import { useLock } from "@/lib/desk/views";
import { toNumber } from "@/lib/format";
import { slots, useActions } from "./actions";
import { CardHead, Load } from "./parts";
import { useUi } from "./ui-state";

const MONEY = { min: 0.01, max: 1e6, step: 1, digits: 2, unit: "USD" };
const SMALL = { ...MONEY, step: 0.5 };
/** Engine membatasi posisi bot per instrumen sampai angka ini. */
const BOT_SLOTS = 3;

/** Rugi harian dan jumlah posisi hanya menahan bot. Batas lot dan risiko per trade juga berlaku untuk order manual. */
export function AccountLimits() {
  const { close } = useUi();
  const limits = useLimits();
  return (
    <section className="nx-card">
      <CardHead title="Batas risiko akun" close={close} label="Tutup panel" />
      <p className="caption nx-muted">Rugi harian dan jumlah posisi hanya menahan bot. Batas lot dan risiko per trade juga berlaku untuk order manual.</p>
      <Load name="Batas risiko" of={limits}>
        <AccountMoney />
        <LotCaps />
      </Load>
    </section>
  );
}

function AccountMoney() {
  const data = useLimits().data;
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.limits);
  const [own, setOwn] = useState<{ loss?: number; risk?: number | null; open?: number }>({});
  const now = {
    loss: toNumber(data?.maxDailyLossUsd) ?? 0,
    risk: toNumber(data?.maxRiskPerTradeUsd),
    open: (data && slotCap(data)) ?? 1,
  };
  const v = { ...now, ...own };
  const changed = v.loss !== now.loss || v.risk !== now.risk || v.open !== now.open;
  const off = !!lock || busy;
  const save = async () => {
    const body: TradingRiskLimitsUpdate = {
      ...(v.loss === now.loss ? {} : { maxDailyLossUsd: fixed(v.loss, 2) }),
      /* Teks kosong menghapus batas ini. */
      ...(v.risk === now.risk ? {} : { maxRiskPerTradeUsd: v.risk === null ? "" : fixed(v.risk, 2) }),
      ...(v.open === now.open ? {} : { maxOpenPositions: v.open, maxTotalPositions: v.open }),
    };
    if (await act.saveLimits(body, "Batas risiko akun tersimpan.")) setOwn({});
  };
  return (
    <div className="nx-form" role="group" aria-label="Batas akun">
      <Stepper
        label="Batas rugi harian"
        {...MONEY}
        min={0}
        value={v.loss}
        onChange={(loss) => setOwn({ ...own, loss })}
        hint={v.loss === 0 ? "0 berarti tanpa batas rugi harian." : "Entry baru dari bot ditolak setelah rugi hari ini mencapai angka ini. Order manual tetap bisa."}
        disabled={off}
      />
      <Switch
        label="Batasi risiko per trade"
        hint={v.risk === null ? "Mati. Risiko ke Stop Loss tidak dibatasi per order." : "Order yang risikonya ke Stop Loss lebih besar ditolak. Order tanpa Stop Loss tidak ikut dihitung."}
        checked={v.risk !== null}
        onChange={(on) => setOwn({ ...own, risk: on ? (now.risk ?? 1) : null })}
        disabled={off}
      />
      {v.risk === null ? null : (
        <Stepper
          label="Risiko maksimal per trade"
          {...MONEY}
          value={v.risk}
          onChange={(risk) => setOwn({ ...own, risk })}
          disabled={off}
        />
      )}
      <Stepper
        label="Posisi terbuka maksimal"
        min={1}
        max={20}
        value={v.open}
        onChange={(open) => setOwn({ ...own, open })}
        hint="Batas untuk entry bot. Order manual tidak dibatasi jumlahnya."
        disabled={off}
      />
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button block loading={busy && changed} disabled={off || !changed} onClick={() => void save()}>
        Simpan batas akun
      </Button>
    </div>
  );
}

/** Lot per instrumen disimpan sendiri, supaya batas biaya spread instrumen itu ikut disesuaikan di engine. */
function LotCaps() {
  const { sym: seen } = useUi();
  const [sym, setSym] = useState<Symbol4>(seen);
  return (
    <div className="nx-form" role="group" aria-label="Batas lot">
      <h3 className="heading">Batas lot</h3>
      <Segmented
        label="Instrumen"
        size="s"
        options={SYMBOLS.map((s) => ({ value: s, label: s }))}
        value={sym}
        onChange={(s) => setSym(s as Symbol4)}
      />
      <LotCap key={sym} sym={sym} />
    </div>
  );
}
function LotCap({ sym }: { sym: Symbol4 }) {
  const cap = useLimits().data?.instruments?.[sym];
  const spec = specOf(useDesk(), sym);
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.limits);
  const [own, setOwn] = useState<{ order?: number; total?: number }>({});
  if (!cap) return <p className="caption nx-muted">Batas lot {sym} belum dikirim server.</p>;
  const order = toNumber(cap.maxLotPerTrade) ?? 0;
  const now = { order, total: toNumber(cap.maxTotalLots) ?? order };
  const v = { ...now, ...own };
  const total = Math.max(v.total, v.order);
  const changed = v.order !== now.order || total !== now.total;
  const off = !!lock || busy;
  const step = { min: spec?.volumeMin ?? 0.01, step: spec?.volumeStep ?? 0.01, digits: 2, unit: "lot", disabled: off };
  const max = spec?.volumeMax ?? 100;
  const save = async () => {
    const body = { activeInstrument: sym, maxLotPerTrade: fixed(v.order, 2), maxTotalLots: fixed(total, 2) };
    if (await act.saveLimits(body, `Batas lot ${sym} tersimpan.`)) setOwn({});
  };
  return (
    <>
      <Stepper label="Lot maksimal per order" {...step} max={max} value={v.order} onChange={(n) => setOwn({ ...own, order: n })} />
      <Stepper
        label="Total lot terbuka maksimal"
        {...step}
        max={max * 20}
        value={total}
        onChange={(n) => setOwn({ ...own, total: n })}
        hint={`Semua posisi dan pending order ${sym} digabung.`}
      />
      <Button block loading={busy && changed} disabled={off || !changed} onClick={() => void save()}>
        Simpan batas lot {sym}
      </Button>
    </>
  );
}

export function BotLimits({ bot }: { bot: BotKey }) {
  const { close } = useUi();
  return (
    <section className="nx-card">
      <CardHead title={`Lot dan risiko ${BOTS[bot].name}`} close={close} label="Tutup panel" />
      {bot === "ai_autopilot" ? <AiRisk /> : <PythonRisk bot={bot} />}
    </section>
  );
}

function PythonRisk({ bot }: { bot: PythonBotId }) {
  const [risk, limits] = [useBotRisk(bot), useLimits()];
  return (
    <Load name="Lot dan risiko" of={[risk, limits]}>
      {risk.data ? <PythonForm key={bot} bot={bot} /> : null}
    </Load>
  );
}
function PythonForm({ bot }: { bot: PythonBotId }) {
  const r = useBotRisk(bot).data!;
  const account = useLimits().data!;
  const desk = useDesk();
  const act = useActions();
  const lock = useLock();
  const { panel } = useUi();
  const busy = useBusy().has(slots.bot(bot));
  const [own, setOwn] = useState<{ lot?: number | null; risk?: number; loss?: number; slots?: number }>({});
  const now = {
    lot: r.fixedLot && !r.adaptiveLot ? r.fixedLot : null,
    risk: r.riskPerTradeUsd,
    loss: r.maxDailyLossUsd,
    slots: Math.min(r.maxPositionsPerInstrument, r.maxOpenPositions),
  };
  const v = { ...now, ...own };
  const changed = (Object.keys(now) as (keyof typeof now)[]).some((k) => v[k] !== now[k]);
  const off = !!lock || busy;
  /* Batas bot tidak boleh melebihi batas akun. Nol berarti batas akunnya mati. */
  const [capRisk, capLoss] = [toNumber(account.maxRiskPerTradeUsd) || null, toNumber(account.maxDailyLossUsd) || null];
  const under = (cap: number | null) => (cap ? `Tidak bisa melebihi batas akun ${usd(cap, false)}.` : undefined);
  const min = Math.max(0.01, ...SYMBOLS.map((s) => specOf(desk, s)?.volumeMin ?? 0.01));
  const save = async () => {
    const body: BotRiskPatch = {
      ...(v.lot === now.lot ? {} : { fixedLot: v.lot, ...(r.adaptiveLot ? { adaptiveLot: false } : {}) }),
      ...(v.risk === now.risk ? {} : { riskPerTradeUsd: v.risk }),
      ...(v.loss === now.loss ? {} : { maxDailyLossUsd: v.loss }),
      ...(v.slots === now.slots
        ? {}
        : { maxPositionsPerInstrument: v.slots, maxOpenPositions: Math.max(v.slots, Math.min(r.maxOpenPositions, slotCap(account))) }),
    };
    if (await act.saveBotRisk(bot, body, panel)) setOwn({});
  };
  return (
    <div className="nx-form" role="group" aria-label={`Lot dan risiko ${BOTS[bot].name}`}>
      <Switch
        label="Lot tetap"
        hint={v.lot === null ? "Mati. Lot dihitung dari risiko per trade dan jarak Stop Loss." : "Setiap entry memakai lot yang sama."}
        checked={v.lot !== null}
        onChange={(on) => setOwn({ ...own, lot: on ? (now.lot ?? min) : null })}
        disabled={off}
      />
      {v.lot === null ? null : (
        <Stepper
          label="Lot per entry"
          unit="lot"
          min={0.01}
          max={100}
          step={0.01}
          digits={2}
          value={v.lot}
          onChange={(lot) => setOwn({ ...own, lot })}
          hint="Entry dilewati bila risikonya di atas risiko per trade. Lot tetap mengikuti batas lot akun."
          disabled={off}
        />
      )}
      <Stepper
        label="Risiko per trade"
        {...SMALL}
        max={Math.min(100, capRisk ?? 100)}
        value={v.risk}
        onChange={(risk) => setOwn({ ...own, risk })}
        {...(capRisk ? { hint: under(capRisk)! } : {})}
        disabled={off}
      />
      <Stepper
        label="Batas rugi harian bot"
        {...SMALL}
        max={Math.min(1000, capLoss ?? 1000)}
        value={v.loss}
        onChange={(loss) => setOwn({ ...own, loss })}
        hint={`Bot berhenti entry sampai besok setelah rugi sebesar ini.${capLoss ? ` ${under(capLoss)}` : ""}`}
        disabled={off}
      />
      <Stepper
        label="Posisi maksimal per instrumen"
        min={1}
        max={Math.min(BOT_SLOTS, slotCap(account))}
        value={v.slots}
        onChange={(n) => setOwn({ ...own, slots: n })}
        disabled={off}
      />
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button block loading={busy && changed} disabled={off || !changed} onClick={() => void save()}>
        Simpan lot dan risiko
      </Button>
    </div>
  );
}

type Mode = "FIXED_BUCKET" | "PERCENT_EQUITY";
function AiRisk() {
  const limits = useLimits();
  const data = limits.data;
  const currency = useDesk().account?.currency ?? "";
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.limits);
  const [own, setOwn] = useState<{ mode?: Mode; value?: number }>({});
  const now = { mode: data?.riskMode ?? "FIXED_BUCKET", value: toNumber(data?.riskValue) };
  const v = { ...now, ...own };
  const changed = v.mode !== now.mode || v.value !== now.value;
  const off = !!lock || busy;
  const percent = v.mode === "PERCENT_EQUITY";
  const save = async () => {
    if (v.value === null) return;
    if (await act.saveLimits({ riskMode: v.mode, riskValue: fixed(v.value, 2) }, "Risiko AI Autopilot tersimpan.")) setOwn({});
  };
  return (
    <Load name="Lot dan risiko" of={limits}>
      {v.value === null ? (
        <p className="caption nx-muted">Setelan risiko AI Autopilot belum dikirim server.</p>
      ) : (
        <div className="nx-form" role="group" aria-label="Risiko AI Autopilot">
          <Segmented
            label="Cara menghitung risiko"
            options={[
              { value: "FIXED_BUCKET", label: "Nominal tetap" },
              { value: "PERCENT_EQUITY", label: "Persen ekuitas" },
            ]}
            value={v.mode}
            /* Angka nominal tidak berarti apa-apa sebagai persen, jadi pindah cara mulai dari 1. */
            onChange={(mode) => setOwn(mode === now.mode ? {} : { mode: mode as Mode, value: 1 })}
            disabled={off}
          />
          <Stepper
            label="Risiko per trade"
            min={0.01}
            max={percent ? 100 : 1e6}
            step={percent ? 0.25 : 0.5}
            digits={2}
            unit={percent ? "%" : currency}
            value={v.value}
            onChange={(value) => setOwn({ ...own, value })}
            hint="Lot dihitung dari angka ini dan jarak Stop Loss, lalu tetap mengikuti batas akun."
            disabled={off}
          />
          {lock ? <p className="caption nx-muted">{lock}</p> : null}
          <Button block loading={busy && changed} disabled={off || !changed} onClick={() => void save()}>
            Simpan risiko
          </Button>
        </div>
      )}
    </Load>
  );
}
