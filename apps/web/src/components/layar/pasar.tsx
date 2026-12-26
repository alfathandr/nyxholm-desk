"use client";

import { useMemo } from "react";
import { Delta, InstrumentMark, InstrumentRow, PriceChart } from "@/components/ui";
import { Sk } from "@/components/ui/base";
import type { Symbol4 } from "@/components/ui/types";
import { useChart, useInstruments } from "@/lib/desk/data";
import { lastPriceAt } from "@/lib/desk/link";
import { analysisOf, nearLevels, timeLabels, type InstrumentView } from "@/lib/desk/market";
import { useBotViews, useNow } from "@/lib/desk/views";
import { UI_ZOOM, useScreen } from "@/lib/desk/layout";
import { clock } from "@/lib/format";
import { Hud } from "./ai-parts";
import { BotRows, Calendar } from "./cards";
import { Empty, Head, Load, Pill } from "./parts";
import { MobileTitle } from "./shell";
import { useAdmin } from "@/lib/session";
import { useUi } from "./ui-state";

const BARS = 84;
function Area({ sym, height, digits, volume }: { sym: Symbol4; height: number; digits: number; volume?: boolean }) {
  const chart = useChart(sym, "M5", 120);
  const candles = useMemo(() => chart.candles.slice(-BARS), [chart.candles]);
  const dense = useScreen().layout === "mobile";
  const times = useMemo(() => timeLabels(candles, "M5"), [candles]);
  return (
    <Load name="Chart" as="chart" space={height} of={chart.query}>
      {candles.length ? (
        <PriceChart
          key={sym}
          candles={candles}
          height={Math.round(height * UI_ZOOM)}
          dense={dense}
          digits={digits}
          series="area"
          bars={BARS}
          controls={false}
          volume={!!volume && candles.some((c) => c.v)}
          times={times}
        />
      ) : (
        <Empty>{chart.empty ?? "Belum ada candle."}</Empty>
      )}
    </Load>
  );
}

function Rows({ spread }: { spread?: boolean }) {
  const { sym, setSym } = useUi();
  const items = useInstruments();
  const bots = useBotViews();
  return items.map((i) => (
    <InstrumentRow
      key={i.symbol}
      symbol={i.symbol}
      name={i.name}
      loading={i.loading}
      price={i.price}
      change={i.day.change}
      tone={i.day.tone}
      {...(spread ? { spread: i.spread } : {})}
      {...(i.day.spark.length > 1 ? { spark: i.day.spark } : {})}
      bots={bots.filter((b) => b.enabled && b.instruments.includes(i.symbol)).map((b) => b.bot)}
      selected={i.symbol === sym}
      closed={i.closed}
      onClick={() => setSym(i.symbol)}
    />
  ));
}

const Price = ({ i }: { i: InstrumentView }) => (
  <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
    <span className="num-xl nx-num">{i.loading ? <Sk w={116} h={26} /> : i.price}</span>
    {i.loading ? <Sk w={56} /> : <Delta value={i.day.change} tone={i.day.tone} size="sm" />}
  </div>
);
const Name = ({ i }: { i: InstrumentView }) => {
  const { active } = useUi();
  return (
    <div className="nx-grow" style={{ display: "flex", flexDirection: "column" }}>
      <span className="heading">{i.symbol}</span>
      <span className="caption nx-muted">{i.active || !active ? i.name : `${i.name} · Hanya dilihat`}</span>
    </div>
  );
};
const Facts = ({ i }: { i: InstrumentView }) =>
  (
    [
      ["Terendah", i.low],
      ["Tertinggi", i.high],
      ["Spread", i.spread],
    ] as const
  ).map(([k, v]) => (
    <div key={k} style={{ display: "flex", flexDirection: "column" }}>
      <span className="caption nx-muted">{k}</span>
      <span className="num-md nx-num">{v}</span>
    </div>
  ));

function Levels({ i }: { i: InstrumentView }) {
  const { active } = useUi();
  const chart = useChart(i.symbol, "M5", 120);
  const near = useMemo(() => {
    const a = analysisOf(chart.full, []);
    return nearLevels([...a.pivots, ...a.liquidity, ...a.profile], i.last, i.digits);
  }, [chart.full, i.last, i.digits]);
  return (
    <section className="nx-card" style={{ gap: 8 }}>
      <h3 className="heading">Level terdekat dari harga</h3>
      <Load name="Level" as="lines" of={chart.query}>
        {near.length ? (
          <div className="ly-four">
            {near.map((n) => (
              <div key={n.label} className="ly-near">
                <span className="caption nx-muted">{n.label}</span>
                <span className="num-md nx-num">{n.price}</span>
                <span className="caption nx-num nx-muted">{n.gap}</span>
              </div>
            ))}
          </div>
        ) : (
          <p className="caption nx-muted">
            {i.active
              ? "Belum ada level untuk instrumen ini."
              : `Level hanya dihitung untuk instrumen aktif${active ? `, sekarang ${active}` : ""}.`}
          </p>
        )}
      </Load>
    </section>
  );
}

function Selected({ i, height }: { i: InstrumentView; height: number }) {
  return (
    <>
      <section
        className="ly-col"
        style={{ background: "var(--surface-1)", borderRadius: "var(--radius-xl)", padding: 16, gap: 12 }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <InstrumentMark symbol={i.symbol} size={48} />
          <Name i={i} />
          <Price i={i} />
          <Pill go style={{ marginLeft: 12 }}>
            Buka di Terminal
          </Pill>
        </div>
        <Area sym={i.symbol} height={height} digits={i.digits} volume />
        <div className="ly-four">
          <Facts i={i} />
        </div>
      </section>
      <Levels i={i} />
    </>
  );
}

function Updated() {
  useNow(5000);
  const at = lastPriceAt();
  return at ? `Diperbarui ${clock(at)} WIB` : null;
}

export function Pasar() {
  const { screen, sym } = useUi();
  const admin = useAdmin();
  const i = useInstruments().find((x) => x.symbol === sym)!;
  const at = <Head tall title={`Bot di ${sym}`} more="Kelola bot" href="/bot" />;
  if (screen.layout === "mobile")
    return (
      <main className="ly-page">
        <MobileTitle title="Pasar" side={<Updated />} />
        <section
          className="ly-col"
          style={{ background: "var(--surface-1)", borderRadius: "var(--radius-xl)", padding: "12px 4px" }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 12, padding: "0 12px" }}>
            <InstrumentMark symbol={sym} size={44} />
            <Name i={i} />
            <Price i={i} />
          </div>
          <Area sym={sym} height={190} digits={i.digits} />
          <div style={{ display: "grid", gridTemplateColumns: "repeat(3, minmax(0, 1fr))", gap: 8, padding: "0 12px" }}>
            <Facts i={i} />
          </div>
          <Pill go style={{ margin: "4px 12px 0" }}>
            Buka di Terminal
          </Pill>
        </section>
        <Head title="Instrumen" />
        <Rows spread />
        <Head title="Kalender ekonomi" />
        <Calendar />
      </main>
    );
  if (screen.layout === "desktop")
    return (
      <div className="d-pasar">
        <div className="nx-scroll ly-col">
          <Head tall title="Instrumen" />
          <Rows />
          {at}
          <BotRows at={sym} />
        </div>
        <div className="nx-scroll ly-col">
          <Selected i={i} height={396} />
        </div>
        <div className="nx-scroll ly-col">
          <Head tall title="Kalender ekonomi" />
          <Calendar />
          {admin ? (
            <>
              <Head tall title="Analisa AI" more="Buka AI" href="/ai" />
              <Hud />
            </>
          ) : null}
        </div>
      </div>
    );
  return (
    <div className="t-pasar t-one">
      <div className="nx-scroll ly-col t-list">
        <Rows />
        {screen.land ? (
          <>
            {at}
            <BotRows at={sym} />
          </>
        ) : null}
      </div>
      <div className="nx-scroll ly-col">
        <Selected i={i} height={screen.land ? 340 : 380} />
        <div className={admin ? "ly-two" : undefined} style={{ alignItems: "start", gap: 12 }}>
          <div className="ly-col">
            <Head title="Kalender ekonomi" />
            <Calendar />
          </div>
          {admin ? (
            <div className="ly-col">
              <Head title="Analisa AI" more="Buka AI" href="/ai" />
              <Hud />
            </div>
          ) : null}
        </div>
        {screen.land ? null : (
          <div className="ly-two t-bots">
            <div style={{ gridColumn: "1 / -1" }}>{at}</div>
            <BotRows at={sym} />
          </div>
        )}
      </div>
    </div>
  );
}
