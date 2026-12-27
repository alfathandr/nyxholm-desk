"use client";

import { useMemo, useState } from "react";
import { BalanceHero, DecisionLogItem, InstrumentRow, PerformanceCard, PositionTable } from "@/components/ui";
import { useRouter } from "next/navigation";
import { cumulative, heroView, performance, PERIODS, periodStart, trades, type Period } from "@/lib/desk/account";
import { useAccount, useAudit, useAutopilot, useDesk, useHistory, useInstruments, usePositions } from "@/lib/desk/data";
import { useBusy } from "@/lib/desk/act";
import { useBotViews, useLock, useNoAccount, usePositionViews } from "@/lib/desk/views";
import { useAdmin } from "@/lib/session";
import { slots } from "./actions";
import { Connect } from "./akun";
import { Hud, useDecisions } from "./ai-parts";
import { BotTiles, CloseMany, Positions, Trades } from "./cards";
import { Empty, Head, Load } from "./parts";
import { Bell, Profile, Share } from "./shell";
import { useUi } from "./ui-state";

function Hero({ header }: { header?: boolean }) {
  const desk = useDesk();
  const account = useAccount();
  const positions = usePositions();
  const items = useHistory().data?.items;
  const curve = useMemo(() => {
    const c = cumulative(trades(items ?? []).filter((t) => t.at >= periodStart("Hari ini")));
    return c.length > 1 ? c : [0, 0];
  }, [items]);
  const v = heroView(desk, positions.data?.items.length ?? null, curve);
  const top = header
    ? [
        <Profile key="p" hero />,
        <span key="a" style={{ display: "flex", gap: 8 }}>
          <Share variant="hero" />
          <Bell variant="hero" />
        </span>,
      ]
    : undefined;
  return (
    <>
      <BalanceHero {...v} loading={account.data === undefined && !account.isError} {...(top ? { header: top } : {})} />
      {account.isError ? (
        <Load name="Saldo" of={account}>
          {null}
        </Load>
      ) : null}
    </>
  );
}

const QUIET = <Empty>Tidak ada posisi terbuka. Bot yang aktif tetap memindai pasar.</Empty>;

function Performance() {
  const [range, setRange] = useState<Period>("Hari ini");
  const desk = useDesk();
  const history = useHistory();
  const items = history.data?.items;
  const p = useMemo(() => performance(desk, items ?? [], range), [desk, items, range]);
  return (
    <Load name="Performa" space={276} of={history}>
      <PerformanceCard
        {...p}
        curve={p.curve.length > 1 ? p.curve : [0, 0]}
        range={range}
        ranges={[...PERIODS]}
        onRange={(r) => setRange(r as Period)}
      />
      {history.data?.truncated ? (
        <p className="caption ly-stale">Riwayat terlalu panjang. Angka periode terlama belum lengkap.</p>
      ) : null}
    </Load>
  );
}

function LastDecisions() {
  const list = useDecisions();
  return (
    <Load name="Keputusan" as="rows" space={128} of={[useAutopilot(), useAudit()]}>
      <div>
        {list.slice(0, 2).map((l) => (
          <DecisionLogItem key={l.id} {...l} actions={l.actions ?? []} defaultOpen={false} />
        ))}
      </div>
    </Load>
  );
}

function Table() {
  const { open, setSym, setFocus } = useUi();
  const lock = useLock();
  const busy = useBusy();
  const router = useRouter();
  const rows = usePositionViews();
  return (
    <Load name="Posisi" as="table" space={136} of={usePositions()}>
      {rows.length ? (
        <PositionTable
          rows={rows.map((p) => ({ ...p, r: p.r ?? "-" }))}
          locked={(id) => !!lock || busy.has(slots.position(String(id)))}
          onEdit={(id) => open({ kind: "levels", id: String(id) })}
          onClose={(id) => open({ kind: "close", id: String(id) })}
          onShare={(id) => open({ kind: "share", of: "position", id: String(id) })}
          onSelect={(id) => {
            const p = rows.find((x) => x.id === id);
            if (!p) return;
            setSym(p.symbol);
            setFocus(p.id);
            router.push("/terminal");
          }}
        />
      ) : (
        QUIET
      )}
    </Load>
  );
}

export function Beranda() {
  const { screen } = useUi();
  const none = useNoAccount();
  const admin = useAdmin();
  if (screen.layout === "mobile") return <Mobile />;
  const tablet = screen.layout === "tablet";
  return (
    <div className={tablet ? "t-home t-one" : "d-home"}>
      <div className="nx-scroll ly-col">
        {none ? (
          <Connect />
        ) : (
          <>
            <Hero />
            <Head title="Posisi berjalan" more="Buka chart" href="/terminal" />
            <CloseMany />
            {tablet ? <Positions two empty={QUIET} /> : <Table />}
            <div className="t-late ly-col">
              <Performance />
            </div>
            <div className="t-late">
              <Head title="Trade terakhir" more="Buka jurnal" href="/jurnal" />
            </div>
            <div className="t-late">
              <Trades two max={2} flat />
            </div>
          </>
        )}
      </div>
      <div className="nx-scroll ly-col">
        <Head title="Bot trading" more="Kelola bot" href="/bot" />
        <BotTiles />
        {admin ? (
          <>
            <Head title="Keputusan AI" more="Buka AI" href="/ai" />
            <Hud />
            {tablet ? null : <LastDecisions />}
          </>
        ) : null}
      </div>
    </div>
  );
}

function Mobile() {
  const { setSym } = useUi();
  const router = useRouter();
  const items = useInstruments();
  const bots = useBotViews();
  const none = useNoAccount();
  return (
    <main className="ly-page is-home">
      <h1 className="nx-sr">Beranda</h1>
      {none ? (
        <>
          <div className="nx-row" style={{ justifyContent: "space-between" }}>
            <Profile />
            <Bell />
          </div>
          <Connect />
        </>
      ) : (
        <>
          <Hero header />
          <Head title="Posisi berjalan" more="Buka chart" href="/terminal" />
          <CloseMany />
          <Positions
            empty={
              <div className="ly-empty">
                <div className="label nx-text">Tidak ada posisi terbuka</div>
                <div className="caption" style={{ marginTop: 4 }}>
                  Bot yang aktif tetap memindai pasar.
                </div>
              </div>
            }
          />
        </>
      )}
      <Head title="Bot trading" />
      <BotTiles />
      <Head title="Instrumen" more="Lihat pasar" href="/pasar" />
      {items.map((i) => (
        <InstrumentRow
          key={i.symbol}
          symbol={i.symbol}
          name={i.name}
          loading={i.loading}
          price={i.price}
          change={i.day.change}
          tone={i.day.tone}
          {...(i.day.spark.length > 1 ? { spark: i.day.spark } : {})}
          bots={bots.filter((b) => b.enabled && b.instruments.includes(i.symbol)).map((b) => b.bot)}
          closed={i.closed}
          onClick={() => {
            setSym(i.symbol);
            router.push("/terminal");
          }}
        />
      ))}
    </main>
  );
}
