"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AlertSettings } from "@/components/layar/alerts";
import { ChartGuide } from "@/components/layar/chart-guide";
import { useChartTools } from "@/components/layar/chart-tools";
import { MonitorFrame, type UsePane } from "@/components/layar/monitor-frame";
import { useRoom } from "@/components/layar/room";
import { useHintBox } from "@/components/layar/hint-box";
import { useSetups } from "@/components/layar/setups";
import { InstrumentTabs } from "@/components/ui/account";
import { AiDrawer, AiFeed, AiPlanCard } from "@/components/ui/ai";
import { BotBadge, Delta, Icon, IconButton, InstrumentMark, Segmented, Sk, Switch } from "@/components/ui/base";
import { ChartBotFilter, ChartToolbar, EventRow, IndicatorList, OrderLevels } from "@/components/ui/chart";
import { PriceChart } from "@/components/ui/price-chart";
import { Wordmark } from "@/components/ui/share";
import { PositionCard, PositionTable, TradeRow } from "@/components/ui/trade";
import type { ChartOrder, PriceChartProps, Symbol4 } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { BASE_PATH } from "@/lib/config";
import { planRows } from "@/lib/desk/ai";
import { alertStore } from "@/lib/desk/alerts";
import { seenIn, symbolOf } from "@/lib/desk/base";
import { calendar } from "@/lib/desk/calendar";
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
import { layersOf } from "@/lib/desk/layers";
import { UI_ZOOM, useScreen } from "@/lib/desk/layout";
import { SECONDS, timeLabels, TIMEFRAMES, wallsOf } from "@/lib/desk/market";
import { countBy } from "@/lib/desk/orders";
import { settle, signalNote } from "@/lib/desk/signal";
import { clock, lot, price, shortSymbol } from "@/lib/format";
import {
  chartOf,
  decisionsOf,
  GUEST_LOT,
  guestMoney,
  signalFrom,
  instruments,
  lastWord,
  liveOf,
  positionRows,
  tradeRows,
  type Board,
} from "@/lib/tamu";
import { useGuestChat } from "./chat";
import { digitsFrom, guestCandles } from "./alerts";
import { Failed, GuestPill, Login, Notice, pathOf, Stale, useBoard, useGuestChart, useNow } from "./data";
import styles from "./tamu.module.css";

type Extra = "indicator" | "calendar" | "settings";
const EXTRA: Record<Extra, string> = { indicator: "Indikator", calendar: "Kalender ekonomi", settings: "Pengaturan chart" };
type Side = "ai" | "pos" | "plan";
const SIDE: Record<Side, string> = { ai: "AI", pos: "Posisi", plan: "Rencana" };
const PROMPTS = ["Kondisi pasar sekarang", "Posisi terbuka"];
const Empty = ({ children }: { children: ReactNode }) => <div className="caption ly-empty">{children}</div>;

type Say = (text: string, long?: boolean) => void;
const silent: Say = () => {};
/** `only` untuk layar pantau, yang timeframe-nya diatur per kotak. */
function useGuest(sym: Symbol4, say: Say = silent, only?: TradingTimeframe) {
  const board = useBoard();
  const [saved, setPrefs] = useState<ChartPrefs>(DEFAULTS);
  const prefs = only ? { ...saved, tf: only } : saved;
  useEffect(() => {
    const stored = loadPrefs("tamu.");
    setPrefs(stored);
    alertStore("tamu.").set({ feature: stored.hint });
  }, []);
  const [focus, setFocus] = useState<string | null>(null);
  const up = (o: Partial<ChartPrefs>) => {
    if (o.hint !== undefined) {
      saveHint(o.hint, "tamu.");
      /* Menyalakan lagi tombolnya selalu menampilkan kotak yang tadi ditutup. */
      alertStore("tamu.").set({ feature: o.hint, ...(o.hint ? { closed: {} } : {}) });
    }
    setPrefs((p) => ({ ...p, ...o }));
  };
  const { tf, on } = prefs;
  const draw = useChartTools(sym, { magnet: prefs.magnet, onMagnet: () => up({ magnet: !prefs.magnet }), say, space: "tamu." });
  const query = useGuestChart(sym, tf);
  /* Server yang belum mengenal parameter instrument selalu menjawab dengan instrumen aktif. */
  const data = symbolOf(query.data?.instrument) === sym ? query.data : undefined;
  const other = !!query.data && !data;
  const candles = useMemo(() => guestCandles(data, tf), [data, tf]);
  const view = board.data && instruments(board.data).find((i) => i.symbol === sym);
  const digits = view?.digits ?? digitsFrom(data);
  const drawn = useMemo(
    () => (board.data ? chartOf(board.data, sym, candles, prefs.history) : { orders: [], markers: [] }),
    [board.data, sym, candles, prefs.history],
  );
  const seen = (b: ChartOrder["bot"]) => seenIn(b, prefs.bots);
  const orders = prefs.orders ? drawn.orders.filter((o) => seen(o.bot)) : [];
  const sel = orders.find((o) => o.id === focus) ?? null;
  const dense = useScreen().layout === "mobile";
  const times = useMemo(() => timeLabels(candles, tf), [candles, tf]);
  const plan = useMemo(() => {
    const a = data?.activity;
    const list = a?.planVisuals;
    if (!list?.length) return null;
    const cycle = a?.latestPlanCycle ?? 0;
    const made = a?.decisions.find((d) => d.cycle === cycle)?.time;
    return { cycle, ...(made ? { madeAt: `${clock(made * 1000)} WIB` } : {}), ...planRows(list, digits) };
  }, [data, digits]);
  const quote = data?.quote;
  const spread = quote ? price(Number(quote.ask) - Number(quote.bid), digits) : "-";
  const spreadNum = quote ? Math.max(0, Number(quote.ask) - Number(quote.bid)) : 0;
  /* Whale Walls dan rekomendasi muncul begitu server mengirimnya (KB-16). */
  const walls = data?.whaleWalls;
  const guestWalls = useMemo(() => (walls ? wallsOf({ supported: true, whaleWalls: walls }) : []), [walls]);
  const layers = useMemo(
    () => layersOf(data, candles, on, tf, { spread: spreadNum, walls: guestWalls, sym }),
    [data, candles, on, tf, spreadNum, guestWalls, sym],
  );
  const layersHere = INDICATORS.filter((q) => q.id !== "wall" || walls);
  const sent = signalFrom(data);
  const hint = sent && settle(sent, candles, quote ? { bid: Number(quote.bid), ask: Number(quote.ask) } : null);
  const box = useHintBox({ sym, space: "tamu.", on: prefs.hint, signal: hint, candles, step: SECONDS[tf] });
  const setups = useSetups({
    sym,
    tf,
    space: "tamu.",
    main: !only,
    dense,
    say,
    candles,
    full: data,
    spread: spreadNum,
    digits,
    walls: guestWalls,
  });
  const volume = candles.some((c) => c.v);
  const lines: NonNullable<PriceChartProps["lines"]> =
    sel || !prefs.plan || !plan
      ? []
      : plan.entries.map((e) => ({ kind: "ai", price: e.price, label: e.side === "buy" ? "AI Buy" : "AI Sell" }));

  const chart = (height: number, wheelZoom: boolean) =>
    candles.length ? (
      <PriceChart
        key={`${sym}-${tf}`}
        candles={candles}
        height={Math.round(height * UI_ZOOM)}
        digits={digits}
        series={prefs.series}
        wheelZoom={wheelZoom}
        dense={dense}
        times={times}
        legend={{ symbol: sym, timeframe: tf, spread }}
        {...layers}
        patterns={setups.aged(layers.patterns)}
        volume={on.vol && volume}
        vpvr={on.vpvr && volume}
        walls={on.wall && walls ? wallsOf({ supported: true, whaleWalls: walls }) : []}
        lines={lines}
        orders={orders}
        markers={
          setups.shown ? [] : drawn.markers.filter((m) => (m.orderId ? orders.some((o) => o.id === m.orderId) : seen(m.bot)))
        }
        focus={sel?.id ?? null}
        onFocus={setFocus}
        footer={
          <ChartBotFilter
            compact
            hide={["custom"]}
            value={prefs.bots}
            onChange={(bots) => up({ bots })}
            counts={countBy(drawn.orders)}
            {...(board.data?.limited ? {} : { history: prefs.history, onHistory: (history: boolean) => up({ history }) })}
          />
        }
        fit={setups.shown ? setups.fit : box.fit}
        overlay={(g) => (
          <>
            {draw.layer(g, {
              candles,
              step: SECONDS[tf],
              digits,
              lot: lot(GUEST_LOT),
              money: (side, entry, exit) => guestMoney(sym, side, entry, exit),
              signal: setups.shown ?? box.shown,
              onHide: box.close,
              note: prefs.hint && sent !== undefined && !setups.shown ? signalNote(hint, false) : null,
            })}
            {setups.layer(g)}
            {setups.shown ? null : box.layer(g)}
            {only || setups.shown || g.focused ? null : (
              <ChartGuide
                g={g}
                hint={prefs.hint && sent !== undefined}
                aside={!!box.shown}
                on={{ ...on, wall: on.wall && !!walls }}
                open={prefs.guide ?? (!dense && g.plot >= 640)}
                onOpen={(guide) => {
                  up({ guide });
                  saveGuide(guide, "tamu.");
                }}
              />
            )}
          </>
        )}
      />
    ) : query.data || query.isError ? (
      <div style={{ height, display: "grid", placeItems: "center" }}>
        {other ? (
          <Empty>
            Chart {sym} belum dibuka untuk tamu.{" "}
            <a href={`${BASE_PATH}/tamu`} className="nx-text">
              Lihat instrumen yang tersedia
            </a>
          </Empty>
        ) : query.isError ? (
          <Failed error={query.error} again={() => void query.refetch()} />
        ) : (
          <Empty>Belum ada candle untuk instrumen ini.</Empty>
        )}
      </div>
    ) : (
      <div className="nx-sk-box" role="status" aria-label="Memuat chart" style={{ height, padding: 12 }}>
        <Sk w="100%" h={height - 24} />
      </div>
    );
  return {
    sym,
    board,
    query,
    data,
    view,
    digits,
    prefs,
    up,
    say,
    focus,
    setFocus,
    sel,
    plan,
    chart,
    tools: draw.tools,
    stopTool: draw.stop,
    layers: layersHere,
    hinted: sent !== undefined,
  };
}
type G = ReturnType<typeof useGuest>;

const Chosen = ({ order, digits }: { order: ChartOrder; digits: number }) => (
  <section className="nx-card" aria-label="Order terpilih">
    <div className="nx-row">
      <BotBadge bot={order.bot} />
      <span className="num-sm nx-num nx-muted nx-grow">{order.r}</span>
      <Delta value={order.pnl} tone={order.tone} size="lg" icon={false} />
    </div>
    <OrderLevels order={order} digits={digits} />
  </section>
);
const Rows = ({ count }: { count: number }) => (
  <div role="status" aria-label="Memuat data" className="nx-card nx-sk-box">
    {Array.from({ length: count }, (_, i) => (
      <Sk key={i} w="100%" h={18} />
    ))}
  </div>
);
function Positions({ g }: { g: G }) {
  const now = useNow(1000);
  if (!g.board.data) return <Rows count={3} />;
  const rows = positionRows(g.board.data, now).filter((p) => p.symbol === g.sym);
  return rows.length ? (
    rows.map(({ id, ...p }) => <PositionCard key={id} {...p} readOnly />)
  ) : (
    <Empty>Tidak ada posisi terbuka di {g.sym}.</Empty>
  );
}
function Trades({ g, all }: { g: G; all?: boolean }) {
  if (!g.board.data) return <Rows count={3} />;
  const rows = tradeRows(g.board.data).filter((t) => all || t.symbol === g.sym);
  return rows.length ? (
    rows.map(({ id, ...t }) => <TradeRow key={id} {...t} />)
  ) : (
    <Empty>Belum ada trade {all ? "" : `${g.sym} `}hari ini.</Empty>
  );
}
/** Riwayat baru ada setelah server menyediakan `board`. */
const History = ({ g }: { g: G }) =>
  g.board.data?.limited ? null : (
    <>
      <div className="ly-head">
        <h2 className="heading">Riwayat hari ini</h2>
      </div>
      <Trades g={g} />
    </>
  );
const Plan = ({ g }: { g: G }) => (g.plan ? <AiPlanCard {...g.plan} /> : <Empty>Belum ada rencana AI untuk {g.sym}.</Empty>);

function Calendar({ g }: { g: G }) {
  const now = useNow(30_000);
  const source = g.data?.economicCalendar;
  const rows = calendar(source?.events ?? [], now);
  if (rows.length) return rows.map(({ id, ...e }) => <EventRow key={id} {...e} />);
  return (
    <Empty>
      {!source || source.status === "unavailable" ? "Sumber kalender sedang tidak tersedia." : "Tidak ada rilis terdekat."}
    </Empty>
  );
}
const Indicators = ({ g }: { g: G }) => (
  <IndicatorList
    items={g.layers.map((q) => ({ ...q, on: g.prefs.on[q.id] }))}
    onToggle={(id) => g.up({ on: { ...g.prefs.on, [id]: !g.prefs.on[id as IndicatorId] } })}
  />
);
const Settings = ({ g }: { g: G }) => (
  <>
    <Switch
      label="Tampilkan order di chart"
      hint="Garis entry dengan nama bot"
      checked={g.prefs.orders}
      onChange={(orders) => g.up({ orders })}
    />
    <Switch label="Rencana AI di chart" hint="Garis titik kuning" checked={g.prefs.plan} onChange={(plan) => g.up({ plan })} />
    {g.board.data?.limited ? null : (
      <Switch
        label="Tampilkan riwayat order"
        hint="Penanda order yang ditutup hari ini"
        checked={g.prefs.history}
        onChange={(history) => g.up({ history })}
      />
    )}
    {g.hinted ? (
      <Switch
        label="Rekomendasi entry di chart"
        hint="Kotak entry, SL, dan TP"
        checked={g.prefs.hint}
        onChange={(hint) => g.up({ hint })}
      />
    ) : null}
    <AlertSettings space="tamu." sound="Hanya di perangkat ini" hinted={g.hinted} />
  </>
);

function Feed({ g, drawer }: { g: G; drawer?: boolean }) {
  const now = useNow(1000);
  const chat = useGuestChat(g.sym);
  const b = g.board.data;
  const past = useMemo(() => (b ? decisionsOf(b, g.sym) : []), [b, g.sym]);
  const items = useMemo(() => [...past, ...chat.messages].sort((x, y) => x.at - y.at), [past, chat.messages]);
  if (!b) return drawer ? null : <Rows count={6} />;
  const live = { ...liveOf(b, now), symbol: g.sym };
  const feed = (
    <AiFeed
      items={items}
      live={live}
      enabled={b.autopilot.phase !== "off"}
      order={drawer ? "newest-first" : "newest-last"}
      filters={b.chat}
      readOnly={!b.chat}
      busy={chat.busy}
      onSend={chat.send}
      prompts={chat.messages.length ? [] : PROMPTS}
      placeholder={`Tanya analisa ${g.sym}`}
    />
  );
  if (!drawer) return feed;
  return (
    <AiDrawer live={live} summary={past.length ? `${g.sym}: ${lastWord(past) ?? "-"}` : "Belum ada keputusan hari ini."}>
      {feed}
    </AiDrawer>
  );
}

function Sheet({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => ref.current?.showModal(), []);
  return (
    <dialog
      ref={ref}
      className={styles["sheet"]}
      aria-label={title}
      onClose={onClose}
      onClick={(e) => e.target === e.currentTarget && ref.current?.close()}
    >
      <div className={styles["box"]}>
        <div className="nx-row">
          <h2 className="heading nx-grow" style={{ paddingLeft: 12 }}>
            {title}
          </h2>
          <IconButton variant="ghost" icon="close" label="Tutup" onClick={() => ref.current?.close()} />
        </div>
        {children}
      </div>
    </dialog>
  );
}
const Back = () => (
  <a
    className="nx-iconbtn nx-iconbtn-solid"
    href={`${BASE_PATH}/tamu`}
    aria-label="Kembali ke pilihan instrumen"
    title="Kembali ke pilihan instrumen"
  >
    <Icon name="left" size={22} />
  </a>
);
/** Tombol alat yang sama di semua layout. */
const basic = (g: G): Record<string, () => void> => ({
  style: () => {
    const series = SERIES[(SERIES.indexOf(g.prefs.series) + 1) % SERIES.length]!;
    g.up({ series });
    g.say(`Tipe chart: ${SERIES_NAME[series]}.`);
  },
  plan: () => g.up({ plan: !g.prefs.plan }),
  hint: () => g.up({ hint: !g.prefs.hint }),
  save: () => g.say(savePrefs(g.prefs, "tamu.") ? "Layout chart tersimpan di perangkat ini." : "Layout chart gagal disimpan."),
});
const shown = (g: G, draw: boolean) => [
  ...(draw ? ["draw"] : []),
  ...(g.prefs.plan ? ["plan"] : []),
  ...(g.prefs.hint ? ["hint"] : []),
];
const lit = (g: G) => g.layers.filter((q) => g.prefs.on[q.id]).length;
const late = (g: G) => (g.board.isError && g.board.data ? <Stale at={clock(g.board.dataUpdatedAt, true)} /> : null);

function Mobile({ g, height }: { g: G; height: number }) {
  const [full, setFull] = useState(false);
  const [sheet, setSheet] = useState<Extra | null>(null);
  const [draw, setDraw] = useState(false);
  const toggle = () => {
    setDraw(!draw);
    g.stopTool();
  };
  const v = g.view;
  const use = (k: string) => {
    if (k === "draw") return toggle();
    if (k === "fullscreen") return setFull(true);
    if (k in EXTRA) return setSheet(k as Extra);
    basic(g)[k]?.();
  };
  const tall = full ? Math.max(260, height - 204 - (draw ? 60 : 0)) : Math.max(260, Math.min(424, height - 220));
  return (
    <main className="ly-term">
      <div className="ly-term-scroll" style={{ paddingBottom: "calc(88px + env(safe-area-inset-bottom))" }}>
        {full ? (
          <div className="nx-row" style={{ justifyContent: "space-between" }}>
            <h1 className="nx-sr">{g.sym}</h1>
            <Segmented
              variant="quiet"
              size="s"
              label="Timeframe"
              options={TIMEFRAMES.map((t) => ({ value: t, label: t }))}
              value={g.prefs.tf}
              onChange={(tf) => g.up({ tf })}
            />
            <span style={{ display: "flex" }}>
              <IconButton variant="ghost" icon="indicator" label="Indikator" onClick={() => setSheet("indicator")} />
              <IconButton variant="ghost" icon="draw" label="Alat gambar" active={draw} onClick={toggle} />
              <IconButton variant="ghost" icon="close" label="Keluar layar penuh" onClick={() => setFull(false)} />
            </span>
          </div>
        ) : (
          <>
            <header className="nx-row" style={{ minHeight: 48, padding: "0 4px" }}>
              <Back />
              <InstrumentMark symbol={g.sym} size={36} />
              <div className="nx-grow" style={{ display: "flex", flexDirection: "column" }}>
                <h1 className="heading">{g.sym}</h1>
                <span className="caption nx-muted">{v ? `${v.name} · Mode tamu` : "Mode tamu"}</span>
              </div>
              <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
                <span className="num-lg nx-num">{g.board.isPending ? <Sk w={92} h={20} /> : (v?.price ?? "-")}</span>
                {v ? <Delta value={v.change} tone={v.tone} size="sm" icon={false} /> : null}
              </div>
            </header>
            <ChartToolbar
              hint={g.hinted}
              hide={["camera"]}
              timeframe={g.prefs.tf}
              onTimeframe={(tf) => g.up({ tf: tf as TradingTimeframe })}
              active={shown(g, draw)}
              onTool={use}
              indicatorCount={lit(g)}
            />
          </>
        )}
        {late(g)}
        {draw ? g.tools("horizontal") : null}
        <div className="ly-chart" style={{ flex: "none" }}>
          {g.chart(tall, full)}
        </div>
        {g.sel ? <Chosen order={g.sel} digits={g.digits} /> : null}
        {full ? null : (
          <>
            <div className="ly-head">
              <h2 className="heading">Posisi terbuka</h2>
            </div>
            <Positions g={g} />
            <History g={g} />
            <Plan g={g} />
            <Notice />
          </>
        )}
      </div>
      <div className="ly-dock" style={{ paddingBottom: "calc(12px + env(safe-area-inset-bottom))" }}>
        <Feed g={g} drawer />
      </div>
      {sheet ? (
        <Sheet title={EXTRA[sheet]} onClose={() => setSheet(null)}>
          {sheet === "indicator" ? (
            <Indicators g={g} />
          ) : sheet === "calendar" ? (
            <Calendar g={g} />
          ) : (
            <div style={{ padding: "0 12px 8px" }}>
              <Settings g={g} />
            </div>
          )}
        </Sheet>
      ) : null}
    </main>
  );
}

/** Tablet dan desktop. Bedanya hanya susunan kolom dan daftar tab samping. */
function Wide({ g, setSym, onMulti }: { g: G; setSym: (s: Symbol4) => void; onMulti: () => void }) {
  const screen = useScreen();
  const desktop = screen.layout === "desktop";
  const port = !desktop && !screen.land;
  const [full, setFull] = useState(false);
  const [draw, setDraw] = useState(desktop);
  const [panel, setPanel] = useState(true);
  const [extra, setExtra] = useState<Extra | null>(null);
  const [picked, setSide] = useState<Side>("ai");
  const [list, setList] = useState("pos");
  const now = useNow(15_000);
  const b: Board | undefined = g.board.data;
  const valid: Side[] = port ? ["pos", "plan"] : desktop && !full ? ["ai", "plan"] : ["ai", "pos", "plan"];
  const side = valid.includes(picked) ? picked : valid[0]!;
  const { sel } = g;
  const open = !full || panel || !!sel || !!extra;
  const closeSide = () => {
    setExtra(null);
    g.setFocus(null);
  };
  const use = (k: string) => {
    if (k === "draw") {
      setDraw(!draw);
      return g.stopTool();
    }
    if (k === "fullscreen") {
      setFull(!full);
      return setPanel(true);
    }
    if (k === "ai") {
      setPanel(!open);
      return closeSide();
    }
    if (k in EXTRA) {
      setExtra(extra === k ? null : (k as Extra));
      return g.setFocus(null);
    }
    basic(g)[k]?.();
  };
  const h = screen.height;
  const guess = desktop
    ? full
      ? h - 132
      : Math.max(320, 476 + Math.round((h - 900) * 0.7))
    : port
      ? Math.max(280, (full ? (open ? h - 628 : h - 140) : h - 694) - (draw ? 60 : 0))
      : Math.max(260, full ? h - 140 : h - 204);
  const fills = desktop ? full : !port;
  const [ref, height] = useRoom(fills, guess);
  const items = b ? instruments(b) : [];
  const rows = b ? positionRows(b, now) : [];
  const limited = b?.limited;
  const head = (title: string) => (
    <div className="nx-row" style={{ justifyContent: "space-between", paddingLeft: 4 }}>
      <h2 className="heading">{title}</h2>
      <IconButton variant="ghost" icon="close" label="Tutup panel samping" onClick={closeSide} />
    </div>
  );
  const body = sel ? (
    <>
      {head("Rencana order")}
      <div className="nx-scroll ly-fill">
        <Chosen order={sel} digits={g.digits} />
      </div>
    </>
  ) : extra ? (
    <>
      {head(EXTRA[extra])}
      <div className="nx-scroll ly-fill ly-col">
        {extra === "indicator" ? (
          <Indicators g={g} />
        ) : extra === "calendar" ? (
          <Calendar g={g} />
        ) : (
          <div className="nx-card">
            <Settings g={g} />
          </div>
        )}
      </div>
    </>
  ) : (
    <>
      <Segmented
        variant="quiet"
        size="s"
        label="Isi panel"
        options={valid.map((v) => ({ value: v, label: SIDE[v] }))}
        value={side}
        onChange={setSide}
      />
      {side === "ai" ? (
        <div className="ly-fill">
          <Feed key={g.sym} g={g} />
        </div>
      ) : (
        <div className="nx-scroll ly-fill ly-col">
          <h2 className="nx-sr">{side === "plan" ? "Rencana AI" : "Posisi terbuka"}</h2>
          {side === "plan" ? (
            <Plan g={g} />
          ) : (
            <>
              <Positions g={g} />
              <History g={g} />
            </>
          )}
        </div>
      )}
    </>
  );
  const aside = (
    <aside
      aria-label="Panel AI"
      className="ly-col"
      style={{ minHeight: 0, ...(port ? {} : { width: desktop ? 400 : 344, flex: "none" }) }}
    >
      {body}
      <p className="caption nx-muted" style={{ textAlign: "center" }}>
        Analisa di halaman ini bukan saran investasi.
      </p>
    </aside>
  );
  return (
    <div className="ly-frame">
      <main className="ly-main">
        <h1 className="nx-sr">Chart {g.sym}</h1>
        {full ? null : (
          <header className="nx-topbar">
            <Back />
            {port ? null : (
              <span style={{ padding: "0 8px" }}>
                <Wordmark width={84} />
              </span>
            )}
            {items.length ? <InstrumentTabs items={items} value={g.sym} onChange={setSym} /> : null}
            <span className="nx-grow" />
            <GuestPill />
            <Login />
          </header>
        )}
        {late(g)}
        <div className="ly-fill" style={{ display: "flex", flexDirection: port ? "column" : "row", gap: port ? 8 : 12 }}>
          <div className="ly-col" style={{ flex: port ? "none" : 1 }}>
            <div className="nx-row" style={{ gap: 12 }}>
              {full && desktop && items.length > 1 ? (
                <Segmented
                  variant="quiet"
                  size="s"
                  label="Instrumen"
                  options={items.map((i) => ({ value: i.symbol, label: shortSymbol(i.symbol) }))}
                  value={g.sym}
                  onChange={setSym}
                />
              ) : null}
              <div className="nx-grow">
                <ChartToolbar
                  hint={g.hinted}
                  hide={["camera"]}
                  timeframe={g.prefs.tf}
                  onTimeframe={(tf) => g.up({ tf: tf as TradingTimeframe })}
                  active={[
                    ...shown(g, draw),
                    ...(full ? ["fullscreen"] : []),
                    ...(full && open ? ["ai"] : []),
                    ...(extra ? [extra] : []),
                  ]}
                  onTool={use}
                  indicatorCount={lit(g)}
                  aiPanel={full}
                />
              </div>
              {desktop && items.length > 1 ? (
                <IconButton variant="ghost" icon="multi" label="Pantau beberapa instrumen" onClick={onMulti} />
              ) : null}
            </div>
            {draw && port ? g.tools("horizontal") : null}
            <div ref={ref} className={fills ? "ly-fill" : undefined} style={{ display: "flex", gap: 8, minHeight: 0 }}>
              {draw && !port ? g.tools("vertical") : null}
              <div className="ly-chart">{g.chart(height, true)}</div>
            </div>
            {desktop && !full ? (
              <section aria-label="Posisi dan riwayat" className="ly-fill ly-col">
                <div style={{ display: "flex" }}>
                  <Segmented
                    variant="quiet"
                    size="s"
                    label="Isi panel bawah"
                    options={[
                      { value: "pos", label: "Posisi", ...(b ? { count: rows.length } : {}) },
                      ...(limited ? [] : [{ value: "his", label: "Riwayat" }]),
                    ]}
                    value={limited ? "pos" : list}
                    onChange={setList}
                  />
                </div>
                <div className="nx-scroll ly-fill">
                  {!b ? (
                    <Rows count={3} />
                  ) : list === "his" && !limited ? (
                    <div className="ly-two">
                      <Trades g={g} all />
                    </div>
                  ) : rows.length ? (
                    <PositionTable
                      readOnly
                      rows={rows.map((p) => ({ ...p, r: p.r ?? "-" }))}
                      selected={g.focus}
                      onSelect={(id) => {
                        const p = rows.find((x) => x.id === id);
                        if (!p) return;
                        setExtra(null);
                        setSym(p.symbol);
                        g.setFocus(g.focus === p.id ? null : p.id);
                        g.up({ orders: true, bots: DEFAULTS.bots.filter((x) => x === p.bot || g.prefs.bots.includes(x)) });
                      }}
                    />
                  ) : (
                    <Empty>Tidak ada posisi terbuka.</Empty>
                  )}
                </div>
              </section>
            ) : null}
          </div>
          {!open ? null : port ? (
            <div className="ly-fill" style={{ display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: 12 }}>
              <div style={{ minHeight: 0 }}>
                <Feed key={g.sym} g={g} />
              </div>
              {aside}
            </div>
          ) : (
            aside
          )}
        </div>
      </main>
    </div>
  );
}

const usePane: UsePane = (sym, tf) => {
  const { view, chart } = useGuest(sym, silent, tf);
  return {
    price: view?.price ?? "-",
    change: view?.change ?? "-",
    tone: view?.tone ?? "flat",
    view: (height) => chart(height, true),
  };
};

export function GuestChart({ start }: { start: Symbol4 }) {
  const screen = useScreen();
  const [sym, pick] = useState(start);
  const [toast, setToast] = useState<{ text: string; ms: number } | null>(null);
  const [multi, setMulti] = useState(false);
  useEffect(() => {
    const t = toast && setTimeout(() => setToast(null), toast.ms);
    return () => clearTimeout(t ?? undefined);
  }, [toast]);
  const say = useCallback<Say>((text, long) => setToast({ text, ms: long ? 6000 : 3000 }), []);
  const g = useGuest(sym, say);
  const setSym = (s: Symbol4) => {
    if (s === sym) return;
    pick(s);
    g.setFocus(null);
    /* Alamat ikut berganti tanpa memuat ulang halaman, supaya pilihan chart tidak hilang. */
    window.history.replaceState(null, "", pathOf(s));
  };
  const mobile = screen.layout === "mobile";
  return (
    <div
      className={`ly ${mobile ? "is-mob" : screen.layout === "desktop" ? "is-desk" : `is-tab ${screen.land ? "is-land" : "is-port"}`}`}
    >
      {g.board.isError && !g.board.data ? (
        <main className="ly-page">
          <header className="nx-row">
            <Back />
            <span className="nx-grow" />
            <Login />
          </header>
          <h1 className="title">{sym}</h1>
          <Failed error={g.board.error} again={() => void g.board.refetch()} />
        </main>
      ) : multi && screen.layout === "desktop" ? (
        <div className="ly-frame">
          <div className="ly-main">
            <MonitorFrame usePane={usePane} space="tamu." end={<GuestPill />} onOpen={setSym} onClose={() => setMulti(false)} />
          </div>
        </div>
      ) : mobile ? (
        <div className="ly-body">
          <Mobile g={g} height={screen.height} />
        </div>
      ) : (
        <Wide g={g} setSym={setSym} onMulti={() => setMulti(true)} />
      )}
      {toast ? (
        <div role="status" className="label ly-toast">
          {toast.text}
        </div>
      ) : null}
    </div>
  );
}
