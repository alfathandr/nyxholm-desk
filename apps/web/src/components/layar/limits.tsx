"use client";

import { botOf } from "@/components/ui/bot-id";
import { useState, type ReactNode } from "react";
import { Button, Icon, Segmented, Stepper, Switch } from "@/components/ui";
import { cx } from "@/components/ui/base";
import type { Symbol4 } from "@/components/ui/types";
import type { BotRiskPatch, PythonBotId } from "@/lib/api/types/bots";
import type { AccountLimit, TradingRiskLimits, TradingRiskLimitsUpdate } from "@/lib/api/types/trading";
import { fixed } from "@/lib/decimal";
import { isOff, slotCap, type BotKey } from "@/lib/desk/account";
import { useBusy } from "@/lib/desk/act";
import { specOf, SYMBOLS, usd } from "@/lib/desk/base";
import { useBotConfig, useBots, useDesk, useLimits } from "@/lib/desk/data";
import { CAPITALS, presetOf, shareOf } from "@/lib/desk/modal";
import { useLock } from "@/lib/desk/views";
import { toNumber } from "@/lib/format";
import { slots, useActions } from "./actions";
import { CardHead, Load } from "./parts";
import { useUi } from "./ui-state";

const MONEY = { min: 0.01, max: 1e6, step: 1, digits: 2, unit: "USD" };
const SMALL = { ...MONEY, step: 0.5 };
/** Engine membatasi posisi bot per instrumen sampai angka ini. */
const BOT_SLOTS = 3;
const BOT_OPEN = 5;

/** Satu batas dengan saklarnya. Isinya hanya tampil saat batas itu menyala. */
function Limit({ children, ...p }: { label: string; hint: string; checked: boolean; onChange: (on: boolean) => void; disabled: boolean; children?: ReactNode }) {
  return (
    <>
      <Switch {...p} />
      {p.checked ? children : null}
    </>
  );
}

/** Rugi harian, jumlah posisi, dan total lot hanya menahan bot. Yang lain juga berlaku untuk order manual. */
export function AccountLimits() {
  const { close } = useUi();
  const limits = useLimits();
  return (
    <section className="nx-card">
      <CardHead title="Batas risiko akun" close={close} label="Tutup panel" />
      <p className="caption nx-muted">
        Setiap batas bisa dimatikan sendiri. Rugi harian, jumlah posisi, dan total lot hanya menahan bot. Yang lain juga berlaku untuk order manual.
      </p>
      <Load name="Batas risiko" of={limits}>
        <AccountMoney />
        <LotCaps />
      </Load>
    </section>
  );
}

/** Daftar batas yang mati selalu dikirim utuh. */
const turn = (now: TradingRiskLimits, name: AccountLimit, on: boolean): AccountLimit[] => [
  ...(now.disabledLimits ?? []).filter((x) => x !== name),
  ...(on ? [] : [name]),
];

function AccountMoney() {
  const data = useLimits().data!;
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.limits);
  const [own, setOwn] = useState<{ loss?: number; risk?: number | null; open?: number; openOn?: boolean; spread?: boolean }>({});
  const now = {
    loss: toNumber(data.maxDailyLossUsd) ?? 0,
    risk: toNumber(data.maxRiskPerTradeUsd),
    open: slotCap(data),
    openOn: !isOff(data, "openPositions"),
    spread: !isOff(data, "spread"),
  };
  const v = { ...now, ...own };
  const changed = (Object.keys(now) as (keyof typeof now)[]).some((k) => v[k] !== now[k]);
  const off = !!lock || busy;
  const save = async () => {
    let next = data;
    if (v.openOn !== now.openOn) next = { ...next, disabledLimits: turn(next, "openPositions", v.openOn) };
    if (v.spread !== now.spread) next = { ...next, disabledLimits: turn(next, "spread", v.spread) };
    const body: TradingRiskLimitsUpdate = {
      ...(v.loss === now.loss ? {} : { maxDailyLossUsd: fixed(v.loss, 2) }),
      /* Teks kosong menghapus batas ini. */
      ...(v.risk === now.risk ? {} : { maxRiskPerTradeUsd: v.risk === null ? "" : fixed(v.risk, 2) }),
      ...(v.open === now.open ? {} : { maxOpenPositions: v.open, maxTotalPositions: v.open }),
      ...(next === data ? {} : { disabledLimits: next.disabledLimits! }),
    };
    if (await act.saveLimits(body, "Batas risiko akun tersimpan.")) setOwn({});
  };
  return (
    <div className="nx-form" role="group" aria-label="Batas akun">
      <Limit
        label="Batasi rugi harian"
        hint={v.loss ? "Entry baru dari bot ditolak setelah rugi hari ini mencapai angka di bawah. Order manual tetap bisa." : "Mati. Bot tidak berhenti karena rugi harian akun."}
        checked={v.loss > 0}
        onChange={(on) => setOwn({ ...own, loss: on ? now.loss || 5 : 0 })}
        disabled={off}
      >
        <Stepper label="Batas rugi harian" {...MONEY} value={v.loss} onChange={(loss) => setOwn({ ...own, loss })} disabled={off} />
      </Limit>
      <Limit
        label="Batasi risiko per trade"
        hint={v.risk === null ? "Mati. Risiko ke Stop Loss tidak dibatasi per order." : "Order yang risikonya ke Stop Loss lebih besar ditolak. Order tanpa Stop Loss tidak ikut dihitung."}
        checked={v.risk !== null}
        onChange={(on) => setOwn({ ...own, risk: on ? (now.risk ?? 1) : null })}
        disabled={off}
      >
        <Stepper label="Risiko maksimal per trade" {...MONEY} value={v.risk ?? 1} onChange={(risk) => setOwn({ ...own, risk })} disabled={off} />
      </Limit>
      <Limit
        label="Batasi jumlah posisi"
        hint={v.openOn ? "Batas untuk entry bot. Order manual tidak dibatasi jumlahnya." : "Mati. Jumlah posisi bot hanya mengikuti batas tiap bot."}
        checked={v.openOn}
        onChange={(openOn) => setOwn({ ...own, openOn })}
        disabled={off}
      >
        <Stepper label="Posisi terbuka maksimal" min={1} max={20} value={v.open} onChange={(open) => setOwn({ ...own, open })} disabled={off} />
      </Limit>
      <Limit
        label="Batasi spread"
        hint={v.spread ? "Order ditolak saat spread melebar melewati batas instrumennya." : "Mati. Order tetap dikirim walau spread sedang lebar."}
        checked={v.spread}
        onChange={(spread) => setOwn({ ...own, spread })}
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
  const data = useLimits().data!;
  const act = useActions();
  const off = !!useLock();
  const busy = useBusy().has(slots.limits);
  const [sym, setSym] = useState<Symbol4>(seen);
  const flip = (name: AccountLimit, text: string) => (on: boolean) =>
    void act.saveLimits({ disabledLimits: turn(data, name, on) }, `${text} ${on ? "menyala" : "dimatikan"}.`);
  const [order, total] = [!isOff(data, "lotPerTrade"), !isOff(data, "totalLots")];
  return (
    <div className="nx-form" role="group" aria-label="Batas lot">
      <h3 className="heading">Batas lot</h3>
      <Switch
        label="Batasi lot per order"
        hint={order ? "Berlaku di semua instrumen, juga untuk order manual." : "Mati. Lot hanya dibatasi oleh Exness."}
        checked={order}
        onChange={flip("lotPerTrade", "Batas lot per order")}
        disabled={off || busy}
      />
      <Switch
        label="Batasi total lot"
        hint={total ? "Semua posisi dan pending order satu instrumen digabung. Hanya menahan bot." : "Mati. Total lot bot tidak dibatasi."}
        checked={total}
        onChange={flip("totalLots", "Batas total lot")}
        disabled={off || busy}
      />
      {order || total ? (
        <>
          <Segmented
            label="Instrumen"
            size="s"
            options={SYMBOLS.map((s) => ({ value: s, label: s }))}
            value={sym}
            onChange={(s) => setSym(s as Symbol4)}
          />
          <LotCap key={sym} sym={sym} order={order} total={total} />
        </>
      ) : null}
    </div>
  );
}
function LotCap({ sym, order: orderOn, total: totalOn }: { sym: Symbol4; order: boolean; total: boolean }) {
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
      {orderOn ? (
        <Stepper label="Lot maksimal per order" {...step} max={max} value={v.order} onChange={(n) => setOwn({ ...own, order: n })} />
      ) : null}
      {totalOn ? (
        <Stepper label="Total lot terbuka maksimal" {...step} max={max * 20} value={total} onChange={(n) => setOwn({ ...own, total: n })} />
      ) : null}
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
      <CardHead title={`Lot dan risiko ${botOf(bot).name}`} close={close} label="Tutup panel" />
      {bot === "ai_autopilot" ? <AiRisk /> : <PythonRisk bot={bot as PythonBotId} />}
    </section>
  );
}

/** Memilih modal langsung mengisi angka di bawahnya. Tidak ada yang tersimpan sebelum tombol simpan ditekan. */
function Capital({ value, onPick, disabled, note }: { value: number | null; onPick: (n: number) => void; disabled: boolean; note: string }) {
  const [other, setOther] = useState(false);
  const free = other || (value !== null && !CAPITALS.includes(value));
  return (
    <div className="nx-field" role="group" aria-label="Modal bot">
      <span className="label">Modal bot ini</span>
      <div className="nx-chips">
        {CAPITALS.map((n) => {
          const on = !free && value === n;
          return (
            <button
              key={n}
              type="button"
              aria-pressed={on}
              className={cx("nx-chip nx-num", on && "is-active")}
              disabled={disabled}
              onClick={() => {
                setOther(false);
                onPick(n);
              }}
            >
              ${n}
            </button>
          );
        })}
        <button type="button" aria-pressed={free} className={cx("nx-chip", free && "is-active")} disabled={disabled} onClick={() => setOther(true)}>
          Lainnya
        </button>
      </div>
      {free ? <Stepper label="Modal lainnya" unit="USD" min={1} max={1e6} step={10} value={value ?? 200} onChange={onPick} disabled={disabled} /> : null}
      <span className="caption nx-muted">{note}</span>
    </div>
  );
}

function PythonRisk({ bot }: { bot: PythonBotId }) {
  const [config, limits] = [useBotConfig(bot), useLimits()];
  return (
    <Load name="Lot dan risiko" of={[config, limits]}>
      {config.data ? <PythonForm key={bot} bot={bot} /> : null}
    </Load>
  );
}

function PythonForm({ bot }: { bot: PythonBotId }) {
  const r = useBotConfig(bot).data!.risk;
  const account = useLimits().data!;
  const sizes = useBots().data?.items.find((b) => b.botId === bot)?.sizingWarnings;
  const desk = useDesk();
  const act = useActions();
  const lock = useLock();
  const { panel } = useUi();
  const busy = useBusy().has(slots.bot(bot));
  const now = {
    capital: r.capitalUsd,
    lot: r.fixedLot && !r.adaptiveLot ? r.fixedLot : null,
    risk: r.riskPerTradeUsd,
    riskOn: r.enableRiskCap,
    loss: r.maxDailyLossUsd,
    lossOn: r.enableDailyLossHalt,
    slots: Math.min(r.maxPositionsPerInstrument, r.maxOpenPositions),
    slotsOn: r.enablePositionLimit,
    streak: r.maxConsecutiveLosses,
    rest: Math.round(r.cooldownSecondsAfterStreak / 60),
    streakOn: r.enableLossStreakCooldown,
    hourly: r.maxTradesPerHour,
    hourlyOn: r.enableTradesPerHour,
  };
  const [own, setOwn] = useState<Partial<typeof now>>({});
  const v = { ...now, ...own };
  const set = (part: Partial<typeof now>) => setOwn((o) => ({ ...o, ...part }));
  const changed = (Object.keys(now) as (keyof typeof now)[]).filter((k) => v[k] !== now[k]);
  const off = !!lock || busy;
  /* Batas bot tidak boleh melebihi batas akun yang menyala. */
  const [capRisk, capLoss] = [toNumber(account.maxRiskPerTradeUsd) || null, toNumber(account.maxDailyLossUsd) || null];
  const under = (cap: number | null) => (cap ? `Tidak bisa melebihi batas akun ${usd(cap, false)}.` : undefined);
  const openCap = isOff(account, "openPositions") ? BOT_OPEN : Math.min(BOT_OPEN, slotCap(account));
  const caps = { risk: Math.min(100, capRisk ?? 100), loss: Math.min(1000, capLoss ?? 1000), slots: Math.min(BOT_SLOTS, openCap) };
  const min = Math.max(0.01, ...SYMBOLS.map((s) => specOf(desk, s)?.volumeMin ?? 0.01));
  const pick = (capital: number) => {
    const p = presetOf(capital, caps);
    set({ capital, lot: null, risk: p.risk, loss: p.loss, slots: p.slots });
  };
  const preset = v.capital ? presetOf(v.capital, caps) : null;
  /* Lot minimum broker bisa terlalu besar untuk modal ini. Jaraknya diperkirakan satu ATR M5. */
  const tight = sizes?.find((w) => w.atrM5 && w.minLotRiskPerPriceUnitUsd * w.atrM5 > v.risk);
  const save = async () => {
    const pairs = {
      capital: { capitalUsd: v.capital },
      lot: { fixedLot: v.lot, ...(r.adaptiveLot ? { adaptiveLot: false } : {}) },
      risk: { riskPerTradeUsd: v.risk },
      riskOn: { enableRiskCap: v.riskOn },
      loss: { maxDailyLossUsd: v.loss },
      lossOn: { enableDailyLossHalt: v.lossOn },
      slots: { maxPositionsPerInstrument: v.slots, maxOpenPositions: Math.max(v.slots, Math.min(r.maxOpenPositions, openCap)) },
      slotsOn: { enablePositionLimit: v.slotsOn },
      streak: { maxConsecutiveLosses: v.streak },
      rest: { cooldownSecondsAfterStreak: v.rest * 60 },
      streakOn: { enableLossStreakCooldown: v.streakOn },
      hourly: { maxTradesPerHour: v.hourly },
      hourlyOn: { enableTradesPerHour: v.hourlyOn },
    } satisfies Record<keyof typeof now, BotRiskPatch>;
    const risk: BotRiskPatch = Object.assign({}, ...changed.map((k) => pairs[k]));
    if (await act.saveBotConfig(bot, { risk }, `Lot dan risiko ${botOf(bot).name} tersimpan.`, panel)) setOwn({});
  };
  return (
    <div className="nx-form" role="group" aria-label={`Lot dan risiko ${botOf(bot).name}`}>
      <Capital
        value={v.capital}
        onPick={pick}
        disabled={off}
        note={
          preset
            ? `Mengisi risiko ${usd(preset.risk, false)} per trade, rugi harian ${usd(preset.loss, false)}, dan ${preset.slots} posisi per instrumen.${preset.capped ? " Sebagian mengikuti batas akun." : ""}`
            : "Pilih untuk mengisi risiko, rugi harian, dan jumlah posisi. Semua angkanya masih bisa diubah."
        }
      />
      <Switch
        label="Lot tetap"
        hint={v.lot === null ? "Mati. Lot dihitung dari risiko per trade dan jarak Stop Loss." : "Setiap entry memakai lot yang sama."}
        checked={v.lot !== null}
        onChange={(on) => set({ lot: on ? (now.lot ?? min) : null })}
        disabled={off}
      />
      {v.lot === null ? null : (
        <Stepper label="Lot per entry" unit="lot" min={0.01} max={100} step={0.01} digits={2} value={v.lot} onChange={(lot) => set({ lot })} disabled={off} />
      )}
      <Stepper
        label="Risiko per trade"
        {...SMALL}
        max={caps.risk}
        value={v.risk}
        onChange={(risk) => set({ risk })}
        {...(capRisk ? { hint: under(capRisk)! } : {})}
        disabled={off}
      />
      <Switch
        label="Batasi risiko per trade"
        hint={
          v.riskOn
            ? "Entry dilewati bila risikonya lebih besar dari angka di atas."
            : "Mati. Entry tetap dikirim walau risikonya lebih besar dari angka di atas."
        }
        checked={v.riskOn}
        onChange={(riskOn) => set({ riskOn })}
        disabled={off}
      />
      {tight ? (
        <p role="status" className="nx-note nx-note-warn">
          <Icon name="warning" size={18} />
          <span>
            Lot minimum {tight.instrument} berisiko sekitar {usd(tight.minLotRiskPerPriceUnitUsd * tight.atrM5!, false)} per trade.{" "}
            {v.riskOn ? "Dengan angka ini sebagian besar entry akan dilewati." : "Risiko sebenarnya bisa lebih besar dari angka di atas."}
          </span>
        </p>
      ) : null}
      <Limit
        label="Batasi rugi harian"
        hint={v.lossOn ? "Bot berhenti entry sampai besok setelah rugi sebesar angka di bawah." : "Mati. Bot tidak berhenti karena rugi hariannya."}
        checked={v.lossOn}
        onChange={(lossOn) => set({ lossOn })}
        disabled={off}
      >
        <Stepper
          label="Batas rugi harian bot"
          {...SMALL}
          max={caps.loss}
          value={v.loss}
          onChange={(loss) => set({ loss })}
          {...(capLoss ? { hint: under(capLoss)! } : {})}
          disabled={off}
        />
      </Limit>
      <Limit
        label="Batasi jumlah posisi"
        hint={v.slotsOn ? "Berlaku untuk bot ini saja." : "Mati. Bot boleh membuka posisi baru setiap ada sinyal."}
        checked={v.slotsOn}
        onChange={(slotsOn) => set({ slotsOn })}
        disabled={off}
      >
        <Stepper label="Posisi maksimal per instrumen" min={1} max={caps.slots} value={v.slots} onChange={(n) => set({ slots: n })} disabled={off} />
      </Limit>
      <Limit
        label="Jeda setelah rugi beruntun"
        hint={v.streakOn ? "Bot istirahat dulu setelah rugi berkali-kali." : "Mati. Bot tetap entry walau rugi beruntun."}
        checked={v.streakOn}
        onChange={(streakOn) => set({ streakOn })}
        disabled={off}
      >
        <Stepper label="Rugi beruntun" unit="kali" min={1} max={20} value={v.streak} onChange={(streak) => set({ streak })} disabled={off} />
        <Stepper label="Lama jeda" unit="menit" min={1} max={1440} step={5} value={v.rest} onChange={(rest) => set({ rest })} disabled={off} />
      </Limit>
      <Limit
        label="Batasi entry per jam"
        hint={v.hourlyOn ? "Mencegah bot membuka terlalu banyak posisi." : "Mati. Jumlah entry per jam tidak dibatasi."}
        checked={v.hourlyOn}
        onChange={(hourlyOn) => set({ hourlyOn })}
        disabled={off}
      >
        <Stepper label="Entry maksimal per jam" min={1} max={120} value={v.hourly} onChange={(hourly) => set({ hourly })} disabled={off} />
      </Limit>
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button block loading={busy && changed.length > 0} disabled={off || !changed.length} onClick={() => void save()}>
        Simpan lot dan risiko
      </Button>
    </div>
  );
}

type Mode = "FIXED_BUCKET" | "PERCENT_EQUITY";
function AiRisk() {
  const limits = useLimits();
  const data = limits.data;
  const account = useDesk().account;
  const currency = account?.currency ?? "";
  const units = toNumber(account?.accountUnitsPerUsd);
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.limits);
  const [own, setOwn] = useState<{ mode?: Mode; value?: number; capital?: number }>({});
  const now = { mode: data?.riskMode ?? "FIXED_BUCKET", value: toNumber(data?.riskValue) };
  const v = { ...now, ...own };
  const changed = v.mode !== now.mode || v.value !== now.value;
  const off = !!lock || busy;
  const percent = v.mode === "PERCENT_EQUITY";
  /* Modal AI tidak disimpan server, jadi dikenali dari angka risikonya. */
  const riskFor = (n: number) => Math.round(n * shareOf(n) * (units ?? 1) * 100) / 100;
  const capital = percent ? null : (own.capital ?? CAPITALS.find((n) => riskFor(n) === v.value) ?? null);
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
          {units ? (
            <Capital
              value={capital}
              onPick={(n) => setOwn({ mode: "FIXED_BUCKET", value: riskFor(n), capital: n })}
              disabled={off}
              note="Mengisi risiko per trade sesuai modal. Rugi harian dan jumlah posisi AI Autopilot diatur di Batas risiko akun."
            />
          ) : null}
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
            onChange={(value) => setOwn({ mode: v.mode, value })}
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
