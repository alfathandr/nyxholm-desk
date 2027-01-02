"use client";

import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  BotBadge,
  Button,
  ChartBotFilter,
  ChartToolbar,
  Delta,
  Icon,
  IconButton,
  IndicatorList,
  InstrumentMark,
  InstrumentRow,
  ModeTag,
  OrderBook,
  OrderLevels,
  OrderTicket,
  PositionTable,
  PriceChart,
  QuickOrder,
  Segmented,
  Stepper,
  Switch,
} from "@/components/ui";
import { cx, Sk } from "@/components/ui/base";
import type { BotId, ChartOrder, PriceChartProps, Symbol4 } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { alertStore } from "@/lib/desk/alerts";
import {
  DEFAULTS,
  INDICATORS,
  loadPrefs,
  saveGuide,
  saveHint,
  savePrefs,
  SERIES,
  SERIES_NAME,
  type ChartPrefs,
  type IndicatorId,
} from "@/lib/desk/chart-prefs";
import { groupOf, isCustom } from "@/components/ui/bot-id";
import { fixed, shift } from "@/lib/decimal";
import { useBusy } from "@/lib/desk/act";
import { cash, currencyOf, isCrypto, marginAt, seenIn, specOf, STOP, SYMBOL_OPTIONS, symbolOf, valueAt } from "@/lib/desk/base";
import {
  useAccount,
  useActivity,
  useBook,
  useBots,
  useChart,
  useConditions,
  useDesk,
  useHistory,
  useInstrument,
  useInstruments,
  useOrders,
  usePositions,
  useSignal,
  useStatus,
} from "@/lib/desk/data";
import { highMargin, lotFor, riskFromPct, spreadWarning } from "@/lib/desk/alarms";
import { layersOf } from "@/lib/desk/layers";
import { defaultLotPresets, loadLotPresets, resetLotPresets, saveLotPresets } from "@/lib/desk/lot-presets";
import { bookOf, SECONDS, timeLabels, TIMEFRAMES, wallsOf } from "@/lib/desk/market";
import { chartMarkers, chartOrders, countBy } from "@/lib/desk/orders";
import { settle, signalNote } from "@/lib/desk/signal";
import { matchTerminalShortcut, TERMINAL_SHORTCUTS } from "@/lib/desk/shortcuts";
import { useCondition, useLock, useMode, useNow, usePending, usePositionViews, useProfiles } from "@/lib/desk/views";
import { lot, price, toNumber } from "@/lib/format";
import { useAdmin } from "@/lib/session";
import { UI_ZOOM, useScreen } from "@/lib/desk/layout";
import { riskReward } from "@/lib/pnl";
import { useLiveQuote } from "@/lib/desk/link";
import { useAlarmLayer } from "./alarm-layer";
import { Alarms } from "./alarms";
import { AlertSettings } from "./alerts";
import dynamic from "next/dynamic";
import { slots, useActions } from "./actions";
const Monitor = dynamic(() => import("./monitor").then((m) => m.Monitor));
import { Feed, Plan, usePlan } from "./ai-parts";
import { BotRows, Calendar, CloseMany, History, Pending, Positions, Trades } from "./cards";
import { ChartGuide } from "./chart-guide";
import { useChartTools } from "./chart-tools";
import { useDraftLayer, type Draft } from "./draft-layer";
import { Dialog, Empty, Head, Load } from "./parts";
import { useRoom } from "./room";
import { useHintBox } from "./hint-box";
import { useLevelLayer } from "./level-layer";
import { useSetups } from "./setups";
import { FeedBadge, LiveTag } from "./shell";
import { useUi } from "./ui-state";

type Extra = "indicator" | "alarm" | "calendar" | "settings";
const NONE: never[] = [];
const NO_POSITION = <Empty>Tidak ada posisi terbuka. Buka dari tombol Buy atau Sell.</Empty>;
const NO_ORDER = <Empty>Tidak ada order limit atau stop yang menunggu.</Empty>;
const BOOK_NOTE = "Data referensi dari bursa kripto. Harga bisa berbeda tipis dari Exness.";
const EXTRA: Record<Extra, string> = { indicator: "Indikator", alarm: "Alarm", calendar: "Kalender ekonomi", settings: "Pengaturan chart" };

/** Semua keadaan chart, dipakai ketiga layout. `only` untuk layar pantau, yang menampilkan beberapa instrumen sekaligus. */
export function useTerminal(only?: Symbol4, tf?: TradingTimeframe) {
  const { sym: seenNow, say, focus, setFocus } = useUi();
  const sym = only ?? seenNow;
  const [saved, setPrefs] = useState<ChartPrefs>(DEFAULTS);
  const prefs = tf ? { ...saved, tf } : saved;
  useEffect(() => {
    const stored = loadPrefs();
    setPrefs(stored);
    alertStore("").set({ feature: stored.hint });
  }, []);
  const up = (o: Partial<ChartPrefs>) => {
    if (o.hint !== undefined) {
      saveHint(o.hint);
      /* Menyalakan lagi tombolnya selalu menampilkan kotak yang tadi ditutup. */
      alertStore("").set({ feature: o.hint, ...(o.hint ? { closed: {} } : {}) });
    }
    setPrefs((p) => ({ ...p, ...o }));
  };
  const i = useInstrument(sym);
  const desk = useDesk();
  const chart = useChart(sym, prefs.tf);
  const positions = usePositions().data?.items;
  const activity = useActivity(sym).data;
  const history = useHistory().data?.items;
  const book = useBook(sym, i.active && isCrypto(sym));
  const pending = usePending();
  const plan = usePlan();
  const admin = useAdmin();
  const draw = useChartTools(sym, { magnet: prefs.magnet, onMagnet: () => up({ magnet: !prefs.magnet }), say });
  const signal = useSignal(i, prefs.hint);
  /* Lot order cepat. Dipakai juga oleh penggaris dan order block. */
  const [chosen, setChosen] = useState<{ sym: Symbol4; lot: number } | null>(null);
  const size = chosen?.sym === sym ? chosen.lot : (specOf(desk, sym)?.volumeMin ?? 0.01);
  const setSize = (v: number) => setChosen({ sym, lot: v });
  /** Mode hitung ukuran order di tiket: isi lot manual, nominal risiko, atau persen ekuitas. */
  const [riskMode, setRiskMode] = useState<"lot" | "amount" | "pct">("lot");
  const [riskAmount, setRiskAmount] = useState<number | null>(null);
  const [riskPct, setRiskPct] = useState<number>(1);
  const [ownDraft, setOwnDraft] = useState<Draft>({ sym, side: "buy", type: "market" });
  const [draftPreview, setDraftPreview] = useState(true);
  const draft: Draft = ownDraft.sym === sym ? ownDraft : { sym, side: ownDraft.side, type: "market" };
  const updateDraft = (patch: Partial<Draft>) => setOwnDraft((cur) => ({ ...(cur.sym === sym ? cur : { sym, side: cur.side, type: "market" }), ...patch, sym }));
  const { candles, full } = chart;
  const found = signal.data?.signal;
  const hint = useMemo(() => found && settle(found, candles, i.quote), [found, candles, i.quote]);
  const { on } = prefs;
  const spread = i.quote ? Math.max(0, i.quote.ask - i.quote.bid) : 0;
  const dense = useScreen().layout === "mobile";
  const box = useHintBox({ sym, on: prefs.hint, signal: hint, candles, step: SECONDS[prefs.tf] });
  const bookWalls = useMemo(() => wallsOf(i.active ? book.data : undefined), [i.active, book.data]);
  const setups = useSetups({ sym, tf: prefs.tf, main: !only, dense, say, candles, full, spread, digits: i.digits, walls: bookWalls });

  const bots = useBots().data?.items;
  /* Tombol filter yang tidak ada isinya tidak ditampilkan. */
  const hide = useMemo<BotId[]>(
    () => [...(admin ? [] : ["ai_autopilot" as const]), ...(bots?.some((b) => isCustom(b.botId)) ? [] : ["custom" as const])],
    [admin, bots],
  );

  const all = useMemo(
    () => chartOrders(desk, sym, positions ?? [], activity, candles),
    [desk, sym, positions, activity, candles],
  );
  /* Order yang pembuatnya tidak diketahui tidak punya tombol filter, jadi selalu tampil. */
  const seen = (b: ChartOrder["bot"]) => seenIn(b, prefs.bots);
  const orders = prefs.orders ? all.filter((o) => seen(o.bot)) : [];
  const sel = orders.find((o) => o.id === focus) ?? null;
  const markers = useMemo(
    () => chartMarkers(desk, sym, orders, activity, history ?? [], candles, prefs.history).filter((m) => seen(m.bot)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [desk, sym, orders, activity, history, candles.length, candles[candles.length - 1]?.t, prefs.history, prefs.bots],
  );
  const barKey = `${candles.length}:${candles[candles.length - 1]?.t ?? 0}`;
  const times = useMemo(
    () => timeLabels(candles, prefs.tf),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [barKey, prefs.tf],
  );
  const layers = useMemo(
    () => layersOf(full, candles, on, prefs.tf, { spread, walls: bookWalls, sym }),
    [full, candles, on, prefs.tf, spread, bookWalls, sym],
  );
  const volume = candles.some((c) => c.v);
  const levels = useLevelLayer({
    sym,
    on: !only && !setups.shown,
    desk,
    digits: i.digits,
    quote: i.quote && { bid: fixed(i.quote.bid, i.digits), ask: fixed(i.quote.ask, i.digits) },
    positions: positions ?? NONE,
    orders: useOrders().data?.items ?? NONE,
    shown: new Set(orders.map((o) => o.id)),
    focus: sel?.id ?? null,
    candles,
  });
  const alarms = useAlarmLayer({ sym, on: !only && !setups.shown, digits: i.digits, candles });
  const conditions = useConditions(sym).data;
  const nowMin = useNow(60_000);
  const margin = highMargin(conditions, nowMin);
  const hmrLeverage = conditions?.higherMarginPeriods.find(
    (x) => Date.parse(x.startsAt) <= nowMin && Date.parse(x.endsAt) > nowMin,
  )?.leverage;

  /* Hitungan pratinjau tiket yang dibagikan dengan garis geser di chart. */
  const statusData = useStatus().data;
  /* Harga order memakai tick langsung. Cache `status` hanya diperbarui sekali per detik. */
  const liveQuote = useLiveQuote(sym);
  const freshQuote = liveQuote ?? statusData?.quote;
  const rawQuote = i.active && freshQuote && symbolOf(freshQuote.instrument) === sym ? freshQuote : null;
  const spreadSpike = spreadWarning(rawQuote, i.digits);
  const draftAway = (from: string, k: number) => shift(from, fixed(k * STOP[sym], i.digits), i.digits);
  const draftQuoteFor = (side: Draft["side"]) =>
    (side === "buy" ? rawQuote?.ask : rawQuote?.bid) ?? fixed((side === "buy" ? i.quote?.ask : i.quote?.bid) ?? 0, i.digits);
  const draftDir = draft.side === "buy" ? 1 : -1;
  const draftWait = (side: Draft["side"], type: Draft["type"]) =>
    draftAway(draftQuoteFor(side), (side === "buy" ? 1 : -1) * (type === "stop" ? 1 : -1));
  const draftEntry = draft.type === "market" ? draftQuoteFor(draft.side) : (draft.price ?? draftWait(draft.side, draft.type));
  const draftSl = draft.sl === undefined ? draftAway(draftEntry, -draftDir) : draft.sl;
  const draftTp = draft.tp === undefined ? draftAway(draftEntry, 2 * draftDir) : draft.tp;
  const unitsPerUsd = toNumber(desk.account?.accountUnitsPerUsd) || 1;
  const effRiskAmount = riskAmount ?? 5 * unitsPerUsd;
  const riskBudget =
    riskMode === "lot"
      ? null
      : riskMode === "amount"
        ? effRiskAmount
        : riskFromPct(riskPct, desk.account?.equity);
  const spec = specOf(desk, sym);
  const lossPerLot =
    i.quote && draftSl ? valueAt(desk, { symbol: sym, side: draft.side, entry: draftEntry, price: draftSl, volume: 1 }) : null;
  const draftSized =
    riskBudget === null
      ? null
      : lotFor(riskBudget, lossPerLot === null ? null : -lossPerLot, {
          min: spec?.volumeMin,
          max: spec?.volumeMax,
          step: spec?.volumeStep,
        });
  const draftLots = riskMode === "lot" ? size : (draftSized?.lot ?? 0);

  const [previewSlotOn, setPreviewSlotOn] = useState(false);
  const draftLayer = useDraftLayer({
    sym,
    on: !only && !setups.shown && !sel && draftPreview && previewSlotOn,
    desk,
    digits: i.digits,
    side: draft.side,
    type: draft.type,
    entry: draftEntry,
    sl: draftSl,
    tp: draftTp,
    lots: draftLots,
    candles,
    onChange: updateDraft,
  });

  const lines: NonNullable<PriceChartProps["lines"]> = sel
    ? []
    : [
        ...(prefs.plan && i.active && plan
          ? plan.entries.map((e) => ({ kind: "ai" as const, price: e.price, label: e.side === "buy" ? "AI Buy" : "AI Sell" }))
          : []),
        ...pending
          .filter((o) => o.symbol === sym && o.price !== null && !levels.handles.has(o.id))
          .map((o) => ({ kind: "pending" as const, price: o.price!, label: o.text.split(" ").slice(0, 2).join(" ") })),
      ];

  const view = (height: number, wheelZoom: boolean) => (
    <Load name="Chart" as="chart" space={height} of={chart.query}>
      {candles.length ? (
        <PriceChart
          key={`${sym}-${prefs.tf}`}
          candles={candles}
          height={Math.round(height * UI_ZOOM)}
          digits={i.digits}
          ask={i.quote?.ask}
          series={prefs.series}
          wheelZoom={wheelZoom}
          dense={dense}
          times={times}
          legend={{ symbol: sym, timeframe: prefs.tf, spread: i.spread }}
          {...layers}
          patterns={setups.aged(layers.patterns)}
          volume={on.vol && volume}
          vpvr={on.vpvr && volume}
          walls={on.wall ? wallsOf(i.active ? book.data : undefined) : []}
          lines={lines}
          orders={orders.map((o) => ({ ...o, ...levels.live(o.id) }))}
          handles={levels.handles}
          axis={[...levels.axis, ...alarms.axis, ...draftLayer.axis]}
          markers={setups.shown ? [] : markers}
          focus={sel?.id ?? null}
          onFocus={setFocus}
          footer={
            <ChartBotFilter
              compact
              hide={hide}
              value={prefs.bots}
              onChange={(bots) => up({ bots })}
              counts={countBy(all)}
              history={prefs.history}
              onHistory={(h) => up({ history: h })}
            />
          }
          fit={setups.shown ? setups.fit : [...box.fit, ...levels.fit, ...alarms.fit, ...draftLayer.fit]}
          overlay={(g) => (
            <>
              {draw.layer(g, {
                candles,
                step: SECONDS[prefs.tf],
                digits: i.digits,
                lot: lot(size),
                money: (side, entry, exit) => {
                  const v = valueAt(desk, { symbol: sym, side, entry, price: exit, volume: size });
                  return v === null ? null : cash(desk, v);
                },
                signal: setups.shown ?? box.shown,
                onHide: box.close,
                note: prefs.hint && !setups.shown ? signalNote(hint, signal.isError) : null,
              })}
              {setups.layer(g)}
              {setups.shown ? null : box.layer(g)}
              {alarms.layer(g)}
              {levels.layer(g)}
              {draftLayer.layer(g)}
              {margin && !only ? (
                <span className={cx("nx-hmr caption nx-num", margin.now && "is-now")} style={{ top: g.height - 4, maxWidth: g.width - 12 }}>
                  {margin.text}
                </span>
              ) : null}
              {tf || setups.shown || g.focused ? null : (
                <ChartGuide
                  g={g}
                  hint={prefs.hint}
                  aside={!!box.shown}
                  ai={admin}
                  on={{ ...on, wall: on.wall && (sym === "BTCUSD" || sym === "ETHUSD") }}
                  open={prefs.guide ?? (!dense && g.plot >= 640)}
                  onOpen={(guide) => {
                    up({ guide });
                    saveGuide(guide);
                  }}
                />
              )}
            </>
          )}
        />
      ) : (
        <div style={{ height, display: "grid", placeItems: "center" }}>
          <Empty>{chart.empty ?? "Belum ada candle."}</Empty>
        </div>
      )}
    </Load>
  );
  const toolbar = {
    style: () => {
      const series = SERIES[(SERIES.indexOf(prefs.series) + 1) % SERIES.length]!;
      up({ series });
      say(`Tipe chart: ${SERIES_NAME[series]}.`);
    },
    plan: () => up({ plan: !prefs.plan }),
    hint: () => up({ hint: !prefs.hint }),
    save: () => say(savePrefs(prefs) ? "Layout chart tersimpan di perangkat ini." : "Layout chart gagal disimpan."),
    camera: () => say("Menyimpan gambar chart belum tersedia di versi ini."),
  };
  return {
    i,
    desk,
    prefs,
    up,
    sel,
    view,
    tools: draw.tools,
    stopTool: draw.stop,
    toolbar,
    admin,
    size,
    setSize,
    riskMode,
    setRiskMode,
    riskAmount: effRiskAmount,
    setRiskAmount,
    riskPct,
    setRiskPct,
    riskBudget,
    draft,
    setDraft: setOwnDraft,
    updateDraft,
    draftPreview,
    setDraftPreview,
    setPreviewSlotOn,
    hmrLeverage,
    margin,
    spreadSpike,
    indicators: INDICATORS.filter((q) => on[q.id]).length,
    book,
  };
}
type T = ReturnType<typeof useTerminal>;

/** Order cepat. Bawaannya tanpa SL dan TP, yang lalu dipasang dari label di chart. */
function useQuick(t: T) {
  const { sym, active } = useUi();
  const { offline, orderLock } = useCondition();
  const status = useStatus().data;
  const live = useLiveQuote(sym);
  const busy = useBusy();
  const act = useActions();
  const lot = t.size;
  const spec = specOf(t.desk, sym);
  const { digits } = t.i;
  /* String asli dari backend, utamakan tick langsung untuk instrumen yang dibuka. */
  const raw =
    (live && symbolOf(live.instrument) === sym ? live : null) ??
    (t.i.active && status?.quote && symbolOf(status.quote.instrument) === sym ? status.quote : null);
  const away = (from: string, k: number) => shift(from, fixed(k * STOP[sym], digits), digits);
  const levels = raw && t.prefs.guard && {
    buy: { stopLoss: away(raw.ask, -1), takeProfit: away(raw.ask, 2) },
    sell: { stopLoss: away(raw.bid, 1), takeProfit: away(raw.bid, -2) },
  };
  const blocked =
    active && sym !== active
      ? `Hanya dilihat. Instrumen aktif: ${active}.`
      : (orderLock ??
        (status?.haltActive
          ? "Kill switch aktif. Buka kunci trading dulu."
          : t.i.closed
            ? "Pasar sedang tutup."
            : raw
              ? null
              : "Menunggu harga dari server."));
  const q = t.i.quote;
  return {
    lot,
    setLot: t.setSize,
    bid: price(q?.bid, digits),
    ask: price(q?.ask, digits),
    raw,
    away,
    blocked,
    busy: busy.has(slots.order),
    note:
      blocked ??
      (levels
        ? `SL Sell ${price(levels.sell.stopLoss, digits)} · Buy ${price(levels.buy.stopLoss, digits)} · TP 2x jarak SL`
        : "Tanpa SL dan TP. Pasang dari label di chart."),
    send: (side: "buy" | "sell") =>
      raw && void act.order({ sym, side, type: "market", volume: fixed(lot, 2), ...(levels ? levels[side] : {}) }),
    size: { minLot: spec?.volumeMin ?? 0.01, maxLot: spec?.volumeMax ?? 200, lotStep: spec?.volumeStep ?? 0.01 },
    /** Hanya ada saat instrumen yang dilihat bukan instrumen aktif. */
    activate: active && sym !== active ? { disabled: !!offline || busy.has(slots.account), run: () => act.activate(sym) } : null,
  };
}
type Quick = ReturnType<typeof useQuick>;
const Activate = ({ sym, q, before }: { sym: Symbol4; q: Quick; before?: (() => void) | undefined }) =>
  q.activate ? (
    <Button
      block
      variant="neutral"
      disabled={q.activate.disabled}
      onClick={() => {
        before?.();
        q.activate!.run();
      }}
    >
      Jadikan {sym} aktif
    </Button>
  ) : null;
function Quick({ t, q }: { t: T; q: Quick }) {
  const sym = t.i.symbol;
  const { minLot, maxLot, lotStep } = q.size;
  const [presets, setPresets] = useState<number[]>(() => defaultLotPresets({ minLot, maxLot, lotStep }));
  const [edit, setEdit] = useState<number[] | null>(null);
  useEffect(() => {
    setPresets(loadLotPresets(sym, { minLot, maxLot, lotStep }));
  }, [sym, minLot, maxLot, lotStep]);

  const warn =
    t.margin?.now || t.spreadSpike ? (
      <>
        {t.margin?.now ? (
          <p className="nx-note nx-note-warn">
            <Icon name="warning" size={16} />
            <span>{t.margin.text}</span>
          </p>
        ) : null}
        {t.spreadSpike ? (
          <p className="nx-note nx-note-warn">
            <Icon name="warning" size={16} />
            <span>{t.spreadSpike.text}</span>
          </p>
        ) : null}
      </>
    ) : null;

  const openEdit = () => {
    const base = [...presets];
    const fall = defaultLotPresets({ minLot, maxLot, lotStep });
    while (base.length < 4) base.push(fall[base.length] ?? minLot);
    setEdit(base.slice(0, 4));
  };
  const saveEdit = () => {
    if (!edit) return;
    setPresets(saveLotPresets(sym, edit, { minLot, maxLot, lotStep }));
    setEdit(null);
  };
  const resetEdit = () => {
    setPresets(resetLotPresets(sym, { minLot, maxLot, lotStep }));
    setEdit(null);
  };

  return (
    <>
      <QuickOrder
        bid={q.bid}
        ask={q.ask}
        spread={t.i.spread}
        spreadWarn={!!t.spreadSpike}
        warn={warn}
        lot={q.lot}
        onLot={q.setLot}
        {...q.size}
        presets={
          <>
            <div className="nx-presets" role="group" aria-label={`Preset lot cepat ${sym}`}>
              {presets.map((v) => {
                const active = Math.abs(q.lot - v) < 1e-6;
                return (
                  <button
                    key={v}
                    type="button"
                    className={cx("nx-chip nx-num", active && "is-active")}
                    aria-pressed={active}
                    disabled={q.busy}
                    onClick={() => q.setLot(v)}
                  >
                    {lot(v)}
                  </button>
                );
              })}
            </div>
            <IconButton variant="ghost" icon="settings" label={`Atur preset lot ${sym}`} onClick={openEdit} />
          </>
        }
        onBuy={() => q.send("buy")}
        onSell={() => q.send("sell")}
        disabled={!!q.blocked || q.busy}
        note={q.note}
        action={q.activate ? <Activate sym={sym} q={q} /> : null}
      />
      {edit ? (
        <Dialog label={`Preset lot ${sym}`} title={`Preset lot ${sym}`} max={420} onClose={() => setEdit(null)}>
          <div className="ly-col" style={{ padding: "0 20px 16px" }}>
            <p className="caption nx-muted">Pilih 4 ukuran lot cepat khusus untuk {sym}. Disimpan di perangkat ini.</p>
            {edit.map((val, idx) => (
              <Stepper
                key={idx}
                label={`Preset ${idx + 1}`}
                value={val}
                min={minLot}
                max={maxLot}
                step={lotStep}
                digits={2}
                onChange={(n) => setEdit((cur) => (cur ? cur.map((x, k) => (k === idx ? n : x)) : cur))}
              />
            ))}
            <div className="nx-two">
              <Button variant="neutral" block onClick={resetEdit}>
                Bawaan
              </Button>
              <Button block onClick={saveEdit}>
                Simpan
              </Button>
            </div>
          </div>
        </Dialog>
      ) : null}
    </>
  );
}

const RISK_PCT_PRESETS = [0.5, 1, 2, 3] as const;
const RISK_USD_PRESETS = [5, 10, 25, 50] as const;

function Ticket({ t, q, onDone }: { t: T; q: Quick; onDone?: () => void }) {
  const { sym, open } = useUi();
  const act = useActions();
  const mode = useMode();
  const profiles = useProfiles();
  const { digits } = t.i;
  const v = t.draft;
  const set = t.setDraft;
  const up = t.updateDraft;
  const { blocked } = q;

  /* Aktifkan pratinjau garis geser di chart selama tiket terbuka di samping chart. */
  useEffect(() => {
    if (onDone) return;
    t.setPreviewSlotOn(true);
    return () => t.setPreviewSlotOn(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onDone]);

  const d = v.side === "buy" ? 1 : -1;
  const quoteFor = (side: Draft["side"]) =>
    (side === "buy" ? q.raw?.ask : q.raw?.bid) ?? fixed((side === "buy" ? t.i.quote?.ask : t.i.quote?.bid) ?? 0, digits);
  const seen = v.side === "buy" ? t.i.quote?.ask : t.i.quote?.bid;
  const now = quoteFor(v.side);
  /** Limit menunggu di harga yang lebih baik, stop di harga yang lebih buruk. */
  const wait = (side: Draft["side"], type: Draft["type"]) =>
    q.away(quoteFor(side), (side === "buy" ? 1 : -1) * (type === "stop" ? 1 : -1));
  const entry = v.type === "market" ? now : (v.price ?? wait(v.side, v.type));
  const sl = v.sl === undefined ? q.away(entry, -d) : v.sl;
  const tp = v.tp === undefined ? q.away(entry, 2 * d) : v.tp;
  const worth = (p: string | null, volume: number) => (seen && p ? valueAt(t.desk, { symbol: sym, side: v.side, entry, price: p, volume }) : null);
  /* Lot dari risiko hanya untuk tiket ini. Lot order cepat tidak ikut berubah. */
  const spec = specOf(t.desk, sym);
  const loss = worth(sl, 1);
  const units = toNumber(t.desk.account?.accountUnitsPerUsd) || 1;
  const currency = currencyOf(t.desk);
  const riskBudget = t.riskBudget;
  const sized =
    riskBudget === null
      ? null
      : lotFor(riskBudget, loss === null ? null : -loss, { min: spec?.volumeMin, max: spec?.volumeMax, step: spec?.volumeStep });
  const lots = t.riskMode === "lot" ? q.lot : (sized?.lot ?? 0);
  const short =
    t.riskMode === "lot" || lots
      ? null
      : t.riskMode === "pct" && riskBudget === null
        ? "Ekuitas akun belum tersedia untuk menghitung persentase risiko."
        : !sl
          ? "Pasang SL dulu, supaya lot bisa dihitung dari jaraknya."
          : sized
            ? `Lot terkecil di jarak SL ini berisiko ${cash(t.desk, sized.least, false)}. Naikkan risikonya atau dekatkan SL.`
            : "Lot belum bisa dihitung. Periksa letak SL.";
  const at = (p: string | null) => worth(p, lots);
  const rr = seen && sl && tp ? riskReward(v.side, Number(entry), Number(sl), Number(tp)) : null;
  const estMargin =
    seen && lots > 0
      ? marginAt(t.desk, { symbol: sym, entry, volume: lots, ...(t.hmrLeverage ? { maxLeverage: t.hmrLeverage } : {}) })
      : null;
  /* Harga tunggu dikunci saat dipilih, supaya tidak ikut bergerak dengan pasar. */
  const fresh = (side: Draft["side"], type: Draft["type"]) =>
    set({
      sym,
      side,
      type,
      ...(type === "market" ? {} : { price: wait(side, type) }),
      ...(sl ? {} : { sl }),
      ...(tp ? {} : { tp }),
    });
  /** NaN: dipasang di jarak bawaan, dan mengikuti harga sampai diubah. */
  const level = (n: number | null) => (n === null ? null : Number.isNaN(n) ? undefined : fixed(n, digits));
  const submit = async () => {
    const order = { sym, side: v.side, type: v.type, volume: fixed(lots, 2), stopLoss: sl, takeProfit: tp };
    if (await act.order(v.type === "market" ? order : { ...order, price: entry })) onDone?.();
  };
  return (
    <OrderTicket
      symbol={sym}
      profile={profiles?.list.find((p) => p.id === profiles.value)?.name ?? "-"}
      {...(mode ? { mode } : {})}
      info={
        <>
          <button type="button" className="label ly-more" onClick={() => open({ kind: "conditions", sym })}>
            Syarat {sym} <Icon name="right" size={16} />
          </button>
          {!onDone ? (
            <Switch
              label="Pratinjau & geser di chart"
              checked={t.draftPreview}
              onChange={t.setDraftPreview}
            />
          ) : null}
          {t.margin ? (
            <p className="nx-note nx-note-warn">
              <Icon name="warning" size={18} />
              <span>{t.margin.text}. Order baru butuh margin lebih besar.</span>
            </p>
          ) : null}
          {t.spreadSpike ? (
            <p className="nx-note nx-note-warn">
              <Icon name="warning" size={18} />
              <span>{t.spreadSpike.text}. Waspadai biaya spread dan slippage.</span>
            </p>
          ) : null}
        </>
      }
      sized={t.riskMode !== "lot"}
      sizing={
        <>
          <Segmented
            variant="quiet"
            size="s"
            label="Mode ukuran order"
            options={[
              { value: "lot", label: "Lot" },
              { value: "amount", label: `Risiko ${currency}` },
              { value: "pct", label: "Risiko %" },
            ]}
            value={t.riskMode}
            onChange={(m) => t.setRiskMode(m as "lot" | "amount" | "pct")}
          />
          {t.riskMode === "amount" ? (
            <>
              <Stepper
                label="Risiko bila kena SL"
                unit={currency}
                min={0.01}
                max={1e6}
                step={units}
                digits={2}
                value={t.riskAmount}
                onChange={t.setRiskAmount}
              />
              <div className="nx-presets" role="group" aria-label="Pilihan cepat nominal risiko">
                {RISK_USD_PRESETS.map((usdVal) => {
                  const val = Number((usdVal * units).toFixed(2));
                  return (
                    <button
                      key={usdVal}
                      type="button"
                      className={cx("nx-chip nx-num", Math.abs(t.riskAmount - val) < 1e-6 && "is-active")}
                      aria-pressed={Math.abs(t.riskAmount - val) < 1e-6}
                      onClick={() => t.setRiskAmount(val)}
                    >
                      {cash(t.desk, val, false)}
                    </button>
                  );
                })}
              </div>
            </>
          ) : t.riskMode === "pct" ? (
            <>
              <Stepper
                label="Risiko dari ekuitas"
                unit="%"
                min={0.1}
                max={50}
                step={0.25}
                digits={2}
                value={t.riskPct}
                onChange={t.setRiskPct}
                {...(riskBudget !== null ? { hint: `Setara ${cash(t.desk, riskBudget, false)} dari ekuitas saat ini.` } : {})}
              />
              <div className="nx-presets" role="group" aria-label="Pilihan cepat persen risiko">
                {RISK_PCT_PRESETS.map((pctVal) => (
                  <button
                    key={pctVal}
                    type="button"
                    className={cx("nx-chip nx-num", Math.abs(t.riskPct - pctVal) < 1e-6 && "is-active")}
                    aria-pressed={Math.abs(t.riskPct - pctVal) < 1e-6}
                    onClick={() => t.setRiskPct(pctVal)}
                  >
                    {`${String(pctVal).replace(".", ",")}%`}
                  </button>
                ))}
              </div>
            </>
          ) : null}
        </>
      }
      type={v.type}
      onType={(type) => fresh(v.side, type as Draft["type"])}
      side={v.side}
      onSide={(side) => fresh(side, v.type)}
      price={Number(entry)}
      onPrice={(p) => up({ price: fixed(p, digits) })}
      lot={lots}
      onLot={q.setLot}
      {...q.size}
      sl={sl === null ? null : Number(sl)}
      onSl={(n) => up({ sl: level(n) })}
      tp={tp === null ? null : Number(tp)}
      onTp={(n) => up({ tp: level(n) })}
      levels={
        <>
          <Switch label="Pasang SL" checked={sl !== null} onChange={(on) => up({ sl: level(on ? NaN : null) })} />
          <Switch label="Pasang TP" checked={tp !== null} onChange={(on) => up({ tp: level(on ? NaN : null) })} />
        </>
      }
      digits={digits}
      risk={cash(t.desk, at(sl))}
      target={cash(t.desk, at(tp))}
      rr={rr === null ? "-" : `1 : ${price(rr, 1)}`}
      margin={cash(t.desk, estMargin, false)}
      busy={q.busy}
      {...((blocked ?? short) ? { blockedReason: (blocked ?? short)! } : {})}
      /* Di samping chart, tombol yang sama sudah ada di atas tiket. */
      action={onDone ? <Activate sym={sym} q={q} before={onDone} /> : null}
      onSubmit={() => void submit()}
    />
  );
}

function Selected({ t, order, large }: { t: T; order: ChartOrder; large?: boolean }) {
  return (
    <>
      <OrderLevels order={order} digits={t.i.digits} />
      {large ? <Actions order={order} /> : null}
    </>
  );
}
function Actions({ order }: { order: ChartOrder }) {
  const { open } = useUi();
  const act = useActions();
  const { lock, orderLock } = useCondition();
  const busy = useBusy().has(slots.position(order.id));
  const p = usePositionViews().find((x) => x.id === order.id);
  const off = !p || !!lock || busy;
  return (
    <div className="nx-pos-act has-share">
      <Button variant="neutral" disabled={off} onClick={() => open({ kind: "levels", id: order.id })}>
        Atur SL/TP
      </Button>
      <Button variant="neutral" disabled={off || !!orderLock} onClick={() => p && act.breakeven(p)}>
        SL ke entry
      </Button>
      <Button variant="sell-soft" disabled={off} onClick={() => open({ kind: "close", id: order.id })}>
        Tutup
      </Button>
      <IconButton
        icon="share"
        label="Bagikan order"
        disabled={!p}
        onClick={() => open({ kind: "share", of: "position", id: order.id })}
      />
    </div>
  );
}
const OrderHead = ({ order, large, end }: { order: ChartOrder; large?: boolean; end?: ReactNode }) => (
  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
    <BotBadge bot={order.bot} />
    {order.mode ? <ModeTag mode={order.mode} /> : null}
    <span className="num-sm nx-num nx-muted nx-grow">{order.r}</span>
    <Delta value={order.pnl} tone={order.tone} {...(large ? { size: "lg" as const } : {})} icon={false} />
    {end}
  </div>
);

function Indicators({ t }: { t: T }) {
  const { say } = useUi();
  const { on } = t.prefs;
  return (
    <IndicatorList
      items={INDICATORS.map((q) => ({ ...q, on: on[q.id] }))}
      onToggle={(id) => t.up({ on: { ...on, [id]: !on[id as IndicatorId] } })}
      onEdit={() => say("Periode indikator belum bisa diatur di aplikasi ini.")}
    />
  );
}
const ChartSettings = ({ t }: { t: T }) => (
  <>
    <Switch
      label="Tampilkan order di chart"
      hint="Garis entry dengan nama bot"
      checked={t.prefs.orders}
      onChange={(orders) => t.up({ orders })}
    />
    <Switch
      label="Tampilkan riwayat order"
      hint="Penanda order yang sudah ditutup"
      checked={t.prefs.history}
      onChange={(history) => t.up({ history })}
    />
    {t.admin ? (
      <Switch label="Rencana AI di chart" hint="Garis titik kuning" checked={t.prefs.plan} onChange={(plan) => t.up({ plan })} />
    ) : null}
    <Switch
      label="Rekomendasi entry di chart"
      hint="Kotak entry, SL, dan TP. Tidak mengirim order"
      checked={t.prefs.hint}
      onChange={(hint) => t.up({ hint })}
    />
    <Switch
      label="SL dan TP otomatis di order cepat"
      hint="Mati berarti order terkirim tanpa SL dan TP"
      checked={t.prefs.guard}
      onChange={(guard) => t.up({ guard })}
    />
    <Switch
      label="Pintasan keyboard"
      hint="Ganti timeframe, alarm, dan layar penuh dari keyboard (desktop)"
      checked={t.prefs.shortcuts}
      onChange={(shortcuts) => t.up({ shortcuts })}
    />
    <AlertSettings sound="Pola candle, posisi bot, dan SL atau TP yang kena" />
  </>
);

function Book({ t }: { t: T }) {
  const { sym, active } = useUi();
  if (!isCrypto(sym)) return <Empty>Order book hanya tersedia untuk BTCUSD dan ETHUSD.</Empty>;
  if (!t.i.active) return <Empty>Order book mengikuti instrumen aktif{active ? `, sekarang ${active}` : ""}.</Empty>;
  const d = t.book.data;
  return (
    <Load name="Order book" of={t.book}>
      {d?.supported && d.bids.length ? (
        <OrderBook {...bookOf(d, t.i.digits)} note={BOOK_NOTE} />
      ) : (
        <Empty>{d?.error ?? "Order book sedang tidak tersedia."}</Empty>
      )}
    </Load>
  );
}

export function Terminal() {
  const { screen } = useUi();
  const t = useTerminal();
  const q = useQuick(t);
  const { setFull } = useUi();
  const [multi, setMulti] = useState(false);
  const show = (on: boolean) => {
    setMulti(on);
    setFull(on);
  };
  if (multi && screen.layout === "desktop") return <Monitor onClose={() => show(false)} />;
  return screen.layout === "mobile" ? <Mobile t={t} q={q} /> : <Wide t={t} q={q} onMulti={() => show(true)} />;
}

/** Tinggi bilah AI di atas tombol order, dengan jaraknya. Hanya ada untuk admin. */
const PEEK = 62;

const count = (n: number | undefined) => (n ? { count: n } : {});

/** Terpisah, supaya harga instrumen lain hanya menggambar ulang daftar ini. */
function InstrumentList({ sym, onPick }: { sym: Symbol4; onPick: (sym: Symbol4) => void }) {
  return (
    <div style={{ padding: "0 8px 12px", display: "grid", gap: 4 }}>
      {useInstruments().map((v) => (
        <InstrumentRow
          key={v.symbol}
          symbol={v.symbol}
          name={v.active ? `${v.name}, aktif` : v.name}
          price={v.price}
          change={v.day.change}
          tone={v.day.tone}
          {...(v.day.spark.length > 1 ? { spark: v.day.spark } : {})}
          selected={v.symbol === sym}
          closed={v.closed}
          onClick={() => onPick(v.symbol)}
        />
      ))}
    </div>
  );
}

function Mobile({ t, q }: { t: T; q: Quick }) {
  const { screen, sym, active, setSym, setFocus, full, setFull } = useUi();
  const [draw, setDraw] = useState(false);
  const [more, setMore] = useState(false);
  const [tab, setTab] = useState("pos");
  const [sheet, setSheet] = useState<Extra | "instrument" | "ticket" | null>(null);
  const positions = usePositions().data?.items;
  const pending = usePending();
  const { i, sel, prefs } = t;
  useEffect(() => setMore(false), [sel?.id]);
  /* Ukuran desain dibuat untuk layar setinggi 844. Selisih tingginya diberikan ke chart. */
  const extra = screen.height - 844 + (t.admin || !full ? 0 : PEEK);
  const peek = t.admin ? 0 : PEEK;
  /* Tinggi catatan di bawah tombol, atau tombol "Jadikan aktif" yang lebih tinggi. */
  const note = q.activate ? 52 : 22;
  /* Ponsel mendatar: panel ada di samping chart, bukan di bawahnya. */
  const flat = screen.height < 500 && screen.land;
  const height = flat
    ? Math.max(180, screen.height - 124 - (draw ? 60 : 0))
    : full
      ? Math.max(260, (sel ? (more ? 318 : 494) : 518) - (draw ? 60 : 0) + extra)
      : 380 - (sel ? 0 : note);
  const pad = (full ? 182 + note : sel ? 292 : 258 + note) - peek;
  const crypto = isCrypto(sym);
  const tabs = [
    { value: "pos", label: "Posisi", ...(positions ? { count: positions.length } : {}) },
    { value: "ord", label: "Order", ...count(pending.length) },
    { value: "his", label: "Riwayat" },
    ...(crypto ? [{ value: "book", label: "Book" }] : []),
  ];
  const shown = tab === "book" && !crypto ? "pos" : tab;
  const use = (k: string) => {
    if (k === "draw") return leaveDraw();
    if (k === "fullscreen") return setFull(true);
    if (k in EXTRA) return setSheet(k as Extra);
    t.toolbar[k as keyof T["toolbar"]]?.();
  };
  const leaveDraw = () => {
    setDraw(!draw);
    t.stopTool();
  };
  const close = () => setSheet(null);
  return (
    <main className="ly-term">
      <div className="ly-term-scroll" style={{ paddingBottom: `calc(${pad}px + env(safe-area-inset-bottom))` }}>
        <h1 className="nx-sr">Terminal</h1>
        {full ? (
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
            <Segmented
              variant="quiet"
              size="s"
              label="Timeframe"
              options={TIMEFRAMES.map((v) => ({ value: v, label: v }))}
              value={prefs.tf}
              onChange={(tf) => t.up({ tf })}
            />
            <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
              <FeedBadge />
              <LiveTag />
              <IconButton variant="ghost" icon="indicator" label="Indikator" onClick={() => setSheet("indicator")} />
              <IconButton variant="ghost" icon="draw" label="Alat gambar" active={draw} onClick={leaveDraw} />
              <IconButton variant="ghost" icon="close" label="Keluar layar penuh" onClick={() => setFull(false)} />
            </div>
          </div>
        ) : (
          <>
            <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "0 4px" }}>
              <button type="button" className="ly-pick" onClick={() => setSheet("instrument")} title="Ganti instrumen">
                <InstrumentMark symbol={sym} size={40} />
                <span style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                  <span className="heading" style={{ display: "flex", alignItems: "center", gap: 4 }}>
                    {sym} <Icon name="down" size={18} />
                  </span>
                  <span className="caption nx-muted" style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    {i.active || !active ? i.name : "Hanya dilihat"} <LiveTag /> <FeedBadge />
                  </span>
                </span>
              </button>
              <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
                <span className="num-lg nx-num">{i.loading ? <Sk w={92} h={20} /> : i.price}</span>
                {i.loading ? <Sk w={48} /> : <Delta value={i.day.change} tone={i.day.tone} size="sm" icon={false} />}
              </div>
              <IconButton icon="plus" label="Order lengkap" onClick={() => setSheet("ticket")} />
            </div>
            <ChartToolbar
              timeframe={prefs.tf}
              onTimeframe={(tf) => t.up({ tf: tf as TradingTimeframe })}
              active={[...(draw ? ["draw"] : []), ...(prefs.plan ? ["plan"] : []), ...(prefs.hint ? ["hint"] : [])]}
              hint
              alarm
              hide={t.admin ? ["camera"] : ["camera", "plan"]}
              onTool={use}
              indicatorCount={t.indicators}
            />
          </>
        )}
        {draw ? t.tools("horizontal") : null}
        <div className="ly-chart" style={{ flex: "none" }}>
          {t.view(height, full)}
        </div>
        {full ? null : (
          <>
            {prefs.plan && i.active && t.admin ? <Plan /> : null}
            <Segmented label="Isi panel" options={tabs} value={shown} onChange={setTab} />
            {shown === "pos" ? (
              <>
                <CloseMany />
                <Positions first={sym} empty={NO_POSITION} />
              </>
            ) : null}
            {shown === "ord" ? <Pending empty={NO_ORDER} /> : null}
            {shown === "his" ? <History /> : null}
            {shown === "book" ? <Book t={t} /> : null}
          </>
        )}
      </div>
      {full ? null : (
        <div
          aria-hidden
          className="ly-fade"
          style={{ height: `calc(${258 + (sel ? 0 : note) - peek}px + env(safe-area-inset-bottom))` }}
        />
      )}
      <div className="ly-dock" style={{ paddingBottom: `calc(${full ? 12 : 84}px + env(safe-area-inset-bottom))` }}>
        {t.admin ? <Feed drawer order="newest-first" /> : null}
        <div className="ly-dock-card">
          {sel ? (
            <section className="nx-card" aria-label="Order terpilih" style={{ padding: "8px 12px 12px", gap: 8 }}>
              <OrderHead
                order={sel}
                end={
                  <IconButton
                    variant="ghost"
                    icon={more ? "down" : "right"}
                    label={more ? "Sembunyikan rincian" : "Tampilkan rincian"}
                    onClick={() => setMore(!more)}
                  />
                }
              />
              {more ? <Selected t={t} order={sel} /> : null}
              <Actions order={sel} />
            </section>
          ) : (
            <Quick t={t} q={q} />
          )}
        </div>
      </div>

      {sheet === "instrument" ? (
        <Dialog label="Pilih instrumen" title="Pilih instrumen" onClose={close}>
          <InstrumentList
            sym={sym}
            onPick={(next) => {
              setSym(next);
              setFocus(null);
              close();
            }}
          />
        </Dialog>
      ) : null}
      {sheet === "indicator" ? (
        <Dialog label="Indikator" title="Indikator" max={460} onClose={close}>
          <Indicators t={t} />
        </Dialog>
      ) : null}
      {sheet === "alarm" ? (
        <Dialog label="Alarm" title="Alarm" onClose={close}>
          <div className="ly-col" style={{ padding: "0 4px 12px" }}>
            <Alarms sym={sym} />
          </div>
        </Dialog>
      ) : null}
      {sheet === "calendar" ? (
        <Dialog label="Kalender ekonomi" title="Kalender ekonomi" onClose={close}>
          <div style={{ padding: "0 4px 12px" }}>
            <Calendar />
          </div>
        </Dialog>
      ) : null}
      {sheet === "settings" ? (
        <Dialog label="Pengaturan chart" title="Pengaturan chart" onClose={close}>
          <div style={{ padding: "0 20px 16px" }}>
            <ChartSettings t={t} />
          </div>
        </Dialog>
      ) : null}
      {sheet === "ticket" ? (
        <Dialog label="Order baru" title="Order baru" onClose={close}>
          <Ticket t={t} q={q} onDone={close} />
        </Dialog>
      ) : null}
    </main>
  );
}

type Side = "ai" | "pos" | "order" | "plan" | "bot" | "book";
const SIDE: Record<Side, string> = { ai: "AI", pos: "Posisi", order: "Order", plan: "Rencana", bot: "Bot", book: "Book" };

/** Tablet dan desktop. Bedanya hanya susunan kolom dan daftar tab samping. */
function Wide({ t, q, onMulti }: { t: T; q: Quick; onMulti: () => void }) {
  const { screen, sym, setSym, focus, setFocus, full, setFull, open: show, dialogs } = useUi();
  const lock = useLock();
  const busy = useBusy();
  const desktop = screen.layout === "desktop";
  const port = !desktop && !screen.land;
  const [draw, setDraw] = useState(desktop);
  const [list, setList] = useState("pos");
  const [picked, setSide] = useState<Side>(port || !t.admin ? "pos" : "ai");
  const [extra, setExtra] = useState<Extra | null>(null);
  const [panel, setPanel] = useState(true);
  const [help, setHelp] = useState(false);
  const account = useAccount().data;
  const positions = usePositions();
  const rows = usePositionViews();
  const pending = usePending();
  const mode = useMode();
  const { prefs, sel } = t;
  const crypto = isCrypto(sym);

  const base: Side[] = desktop
    ? full
      ? ["ai", "pos", "order"]
      : ["ai", "order", "plan", "bot"]
    : port
      ? ["pos", "order", "plan", "bot"]
      : full
        ? ["ai", "pos", "order"]
        : ["ai", "pos", "order", "plan", "bot"];
  /* AI dan rencananya hanya untuk admin. Tablet potret menampilkan AI sebagai kolom sendiri, bukan tab. */
  const mine = t.admin ? base : base.filter((v) => v !== "ai" && v !== "plan");
  const valid: Side[] = crypto ? [...mine, "book"] : mine;
  const side = valid.includes(picked) ? picked : valid[0]!;
  const view = sel ? "sel" : (extra ?? side);
  const open = !full || panel || !!sel || !!extra;

  const use = (k: string) => {
    if (k === "draw") {
      setDraw(!draw);
      return t.stopTool();
    }
    if (k === "fullscreen") {
      setFull(!full);
      return setPanel(true);
    }
    if (k === "ai") {
      setPanel(!panel || !!extra || !!sel);
      setExtra(null);
      setFocus(null);
      return setSide("ai");
    }
    if (k in EXTRA) {
      setExtra(extra === k ? null : (k as Extra));
      return setFocus(null);
    }
    t.toolbar[k as keyof T["toolbar"]]?.();
  };
  const closeSide = () => {
    setFocus(null);
    setExtra(null);
  };

  /* Pintasan keyboard desktop (nonaktif saat dialog terbuka atau fokus ada di input). */
  useEffect(() => {
    if (!desktop || !prefs.shortcuts) return;
    const onKey = (e: KeyboardEvent) => {
      if (dialogs > 0) return;
      const hit = matchTerminalShortcut(e);
      if (!hit) return;
      if (hit.kind === "escape") {
        if (sel || extra) {
          e.preventDefault();
          setFocus(null);
          setExtra(null);
        } else if (full) {
          e.preventDefault();
          setFull(false);
        }
        return;
      }
      e.preventDefault();
      if (hit.kind === "tf") return t.up({ tf: hit.tf });
      if (hit.kind === "alarm") {
        setExtra((cur) => (cur === "alarm" ? null : "alarm"));
        return setFocus(null);
      }
      if (hit.kind === "fullscreen") {
        setFull(!full);
        return setPanel(true);
      }
      if (hit.kind === "preview") {
        const next = !t.draftPreview;
        t.setDraftPreview(next);
        if (next) {
          setExtra(null);
          setFocus(null);
          setSide("order");
          setPanel(true);
        }
        return;
      }
      if (hit.kind === "draw") {
        setDraw((v) => !v);
        return t.stopTool();
      }
      if (hit.kind === "multi") return onMulti();
      if (hit.kind === "help") return setHelp((v) => !v);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [desktop, prefs.shortcuts, dialogs, sel, extra, full, t, setFocus, setFull, onMulti]);

  const h = screen.height;
  const guess = desktop
    ? full
      ? h - 128
      : Math.max(320, h - 440)
    : port
      ? Math.max(280, (full ? (open ? h - 678 : h - 204) : h - 720) - (draw ? 60 : 0))
      : Math.max(260, full ? h - 140 : h - 204);
  /* Di desktop biasa dan tablet potret, sisa tinggi dipakai panel di bawah chart. */
  const fills = desktop ? full : !port;
  const [rowRef, height] = useRoom(fills, guess);

  const symbols = <Segmented variant="quiet" size="s" label="Instrumen" options={SYMBOL_OPTIONS} value={sym} onChange={setSym} />;
  const tag = mode ? <ModeTag mode={mode} /> : null;
  const inline = full && (desktop || (!port && !open));

  const closeHead = (title: string) => (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", paddingLeft: 4 }}>
      <h2 className="heading">{title}</h2>
      <IconButton variant="ghost" icon="close" label="Tutup panel samping" onClick={closeSide} />
    </div>
  );
  const scroll = (body: ReactNode) => <div className="nx-scroll ly-fill ly-col">{body}</div>;
  const feed = <Feed order="newest-last" />;
  const body = {
    ai: <div className="ly-fill">{feed}</div>,
    pos: scroll(
      desktop ? (
        <>
          <CloseMany />
          <Positions empty={<Empty>Tidak ada posisi terbuka.</Empty>} />
        </>
      ) : (
        <>
          <CloseMany />
          <Pending />
          <Positions empty={<Empty>Tidak ada posisi terbuka.</Empty>} />
          <Head title="Riwayat hari ini" more="Buka jurnal" href="/jurnal" />
          <Trades max={12} />
        </>
      ),
    ),
    order: scroll(<Ticket t={t} q={q} />),
    plan: scroll(<Plan of={sym} />),
    bot: scroll(<BotRows />),
    book: scroll(<Book t={t} />),
    indicator: (
      <>
        {closeHead(EXTRA.indicator)}
        {scroll(<Indicators t={t} />)}
      </>
    ),
    alarm: (
      <>
        {closeHead(EXTRA.alarm)}
        {scroll(<Alarms sym={sym} />)}
      </>
    ),
    calendar: (
      <>
        {closeHead(EXTRA.calendar)}
        {scroll(<Calendar />)}
      </>
    ),
    settings: (
      <>
        {closeHead(EXTRA.settings)}
        <div className="nx-card">
          <ChartSettings t={t} />
        </div>
      </>
    ),
    sel: sel ? (
      <>
        {closeHead("Rencana order")}
        {scroll(
          <>
            <section className="nx-card">
              <OrderHead order={sel} large />
              <Selected t={t} order={sel} large />
            </section>
            <p className="caption nx-muted" style={{ padding: "0 4px" }}>
              {desktop ? "Tekan Esc atau tombol tutup untuk kembali ke tiket order." : "Tekan tombol tutup untuk kembali."}
            </p>
          </>,
        )}
      </>
    ) : null,
  }[view];
  const aside = (
    <>
      <Quick t={t} q={q} />
      {sel || extra ? null : (
        <Segmented
          variant="quiet"
          size="s"
          label="Isi panel kanan"
          options={valid.map((v) => ({ value: v, label: SIDE[v] }))}
          value={side}
          onChange={setSide}
        />
      )}
      {body}
    </>
  );

  return (
    <div className="ly-fill" style={{ display: "flex", flexDirection: port ? "column" : "row", gap: port ? 8 : 12 }}>
      <div className="ly-col" style={{ flex: port ? "none" : 1 }}>
        {full && port ? (
          <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            {symbols}
            {tag}
          </div>
        ) : null}
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          {inline ? (
            <>
              {symbols}
              {tag}
              <FeedBadge />
            </>
          ) : null}
          <div className="nx-grow">
            <ChartToolbar
              timeframe={prefs.tf}
              onTimeframe={(tf) => t.up({ tf: tf as TradingTimeframe })}
              active={[
                ...(draw ? ["draw"] : []),
                ...(prefs.plan ? ["plan"] : []),
                ...(prefs.hint ? ["hint"] : []),
                ...(full ? ["fullscreen"] : []),
                ...(full && panel && view === "ai" ? ["ai"] : []),
                ...(extra ? [extra] : []),
              ]}
              onTool={use}
              indicatorCount={t.indicators}
              aiPanel={full && t.admin}
              hide={t.admin ? [] : ["plan"]}
              hint
              alarm
            />
          </div>
          {desktop ? (
            <>
              <IconButton variant="ghost" icon="info" label="Pintasan keyboard (?)" onClick={() => setHelp(true)} />
              <IconButton variant="ghost" icon="multi" label="Pantau beberapa instrumen" onClick={onMulti} />
            </>
          ) : null}
        </div>
        {draw && port ? t.tools("horizontal") : null}
        <div ref={rowRef} className={fills ? "ly-fill" : undefined} style={{ display: "flex", gap: 8, minHeight: 0 }}>
          {draw && !port ? t.tools("vertical") : null}
          <div className="ly-chart">{t.view(height, true)}</div>
        </div>
        {desktop && !full ? (
          <section aria-label="Order dan riwayat" className="ly-fill ly-col">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
              <Segmented
                variant="quiet"
                size="s"
                label="Isi panel bawah"
                options={[
                  { value: "pos", label: "Posisi", ...(positions.data ? { count: rows.length } : {}) },
                  { value: "ord", label: "Order", ...count(pending.length) },
                  { value: "his", label: "Riwayat" },
                ]}
                value={list}
                onChange={setList}
              />
              <div className="nx-row">
                {list === "pos" ? <CloseMany small /> : null}
                <span className="label nx-num nx-muted" style={{ paddingRight: 8 }}>
                  Floating {cash(t.desk, account?.floatingPnl)}
                </span>
              </div>
            </div>
            <div className="nx-scroll ly-fill">
              {list === "pos" ? (
                <Load name="Posisi" as="table" space={136} of={positions}>
                  {rows.length ? (
                    <PositionTable
                      rows={rows.map((p) => ({ ...p, r: p.r ?? "-" }))}
                      locked={(id) => !!lock || busy.has(slots.position(String(id)))}
                      onEdit={(id) => show({ kind: "levels", id: String(id) })}
                      onClose={(id) => show({ kind: "close", id: String(id) })}
                      selected={focus}
                      onSelect={(id) => {
                        const p = rows.find((x) => x.id === id);
                        if (!p) return;
                        const again = focus === p.id;
                        setSym(p.symbol);
                        setFocus(again ? null : p.id);
                        t.up({
                          orders: true,
                          ...(seenIn(p.bot, prefs.bots) ? {} : { bots: [...prefs.bots, groupOf(p.bot)] }),
                        });
                      }}
                      onShare={(id) => show({ kind: "share", of: "position", id: String(id) })}
                    />
                  ) : (
                    NO_POSITION
                  )}
                </Load>
              ) : list === "ord" ? (
                <div style={{ display: "grid", gap: 4 }}>
                  <Pending wide empty={NO_ORDER} />
                </div>
              ) : (
                <History two />
              )}
            </div>
          </section>
        ) : null}
      </div>
      {!open ? null : port ? (
        <div className="ly-fill" style={{ display: "grid", gridTemplateColumns: t.admin ? "repeat(2, minmax(0, 1fr))" : "minmax(0, 1fr)", gap: 12 }}>
          {t.admin ? <div style={{ minHeight: 0 }}>{feed}</div> : null}
          <aside aria-label="Panel order" className="ly-col" style={{ minHeight: 0 }}>
            {aside}
          </aside>
        </div>
      ) : (
        <aside
          aria-label={t.admin ? "Panel order dan AI" : "Panel order"}
          className={desktop ? "nx-dense ly-col" : "ly-col"}
          style={{ width: desktop ? 352 : 344, flex: "none", minHeight: 0 }}
        >
          {full && !desktop ? (
            <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
              <div className="nx-grow">{symbols}</div>
              {tag}
            </div>
          ) : null}
          {aside}
        </aside>
      )}
      {help ? (
        <Dialog label="Pintasan keyboard" title="Pintasan keyboard" max={440} onClose={() => setHelp(false)}>
          <div className="ly-col" style={{ padding: "0 20px 16px" }}>
            <div className="nx-kbd-list">
              {TERMINAL_SHORTCUTS.map((s) => (
                <div key={s.key} className="nx-kbd-row">
                  <span className="body">{s.label}</span>
                  <kbd className="nx-kbd">{s.key}</kbd>
                </div>
              ))}
            </div>
            <p className="caption nx-muted">
              {prefs.shortcuts
                ? "Pintasan aktif saat fokus tidak berada di kolom ketik. Bisa dimatikan di Pengaturan chart."
                : "Pintasan keyboard sedang dimatikan. Aktifkan lagi di Pengaturan chart."}
            </p>
          </div>
        </Dialog>
      ) : null}
    </div>
  );
}
