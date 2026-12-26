"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { BalanceHero, BotBadge, Delta, InstrumentMark, ModeTag, PerformanceCard, PositionCard, StatusPill, TradeRow } from "@/components/ui";
import { Empty, Head, Load } from "@/components/layar/parts";
import { userDesk, usersApi } from "@/lib/api/auth";
import { cumulative, heroView, performance, PERIODS, periodStart, pythonBot, trades, type Period } from "@/lib/desk/account";
import { modeOf, type Desk } from "@/lib/desk/base";
import { loadHistory } from "@/lib/desk/data";
import { byDay, pendingViews, positionView, tradeViews } from "@/lib/desk/orders";
import { nameOpen } from "@/lib/desk/owners";
import { useNow } from "@/lib/desk/views";
import { Screen } from "./frame";
import { AdminOnly, KEY } from "./users-screen";

const NONE: ReadonlySet<string> = new Set();
const line = (list: number[]) => (list.length > 1 ? list : [0, 0]);

/** Akun Exness milik pengguna lain, hanya untuk dilihat. Tidak ada tombol order karena server juga tidak menerimanya. */
export const UserDeskScreen = ({ id }: { id: string }) => (
  <AdminOnly>
    <UserDesk id={id} />
  </AdminOnly>
);

function UserDesk({ id }: { id: string }) {
  const api = useMemo(() => userDesk(id), [id]);
  const key = (part: string) => [...KEY, id, part];
  const people = useQuery({ queryKey: KEY, queryFn: ({ signal }) => usersApi.list(signal) });
  const summary = useQuery({ queryKey: [...KEY, "trading"], queryFn: ({ signal }) => usersApi.trading(signal), refetchInterval: 15_000 });
  const account = useQuery({ queryKey: key("account"), queryFn: ({ signal }) => api.account(signal), refetchInterval: 5000 });
  const positions = useQuery({
    queryKey: key("positions"),
    queryFn: async ({ signal }) => nameOpen((await api.positions(signal)).items, signal, api),
    refetchInterval: 5000,
  });
  const orders = useQuery({ queryKey: key("orders"), queryFn: ({ signal }) => api.orders(signal), refetchInterval: 5000 });
  const bots = useQuery({ queryKey: key("bots"), queryFn: ({ signal }) => api.overview(signal), refetchInterval: 15_000 });
  const history = useQuery({
    queryKey: key("history"),
    queryFn: ({ signal }) => loadHistory(api.history, api, signal),
    refetchInterval: 30_000,
  });
  const [range, setRange] = useState<Period>("Hari ini");
  const now = useNow(15_000);

  const person = people.data?.find((u) => u.id === id);
  const mine = summary.data?.items.find((t) => t.userId === id);
  const demo = mine?.accountMode === "demo";
  const desk: Desk = useMemo(() => ({ specs: [], account: account.data, demo }), [account.data, demo]);
  const items = history.data?.items;
  const curve = useMemo(() => line(cumulative(trades(items ?? []).filter((t) => t.at >= periodStart("Hari ini")))), [items]);
  const perf = useMemo(() => performance(desk, items ?? [], range), [desk, items, range]);
  const closed = useMemo(() => tradeViews(desk, items ?? []).slice(0, 50), [desk, items]);
  const pending = pendingViews(desk, orders.data?.items ?? []);
  return (
    <Screen title={person?.name ?? "Akun pengguna"} back="/pengguna">
      <div className="nx-row">
        <div className="nx-grow" style={{ display: "grid", gap: 2, minWidth: 0 }}>
          <h2 className="heading ly-break">{mine?.accountAlias || person?.name || "Akun pengguna"}</h2>
          <span className="caption nx-muted">Hanya bisa dilihat.</span>
        </div>
        {mine?.accountMode ? <ModeTag mode={modeOf(desk)} /> : null}
      </div>
      <Load name="Saldo" space={200} of={account}>
        <BalanceHero {...heroView(desk, positions.data?.length ?? null, curve)} />
      </Load>
      <Head title="Posisi terbuka" />
      <Load name="Posisi" as="positions" of={positions}>
        {(positions.data ?? []).map((p) => {
          const { id: at, raw: _, ...view } = positionView(desk, p, undefined, NONE, now);
          return <PositionCard key={at} {...view} readOnly />;
        })}
        {positions.data?.length ? null : <Empty>Tidak ada posisi terbuka.</Empty>}
      </Load>
      {pending.length ? (
        <>
          <Head title="Order menunggu" />
          {pending.map((o) => (
            <div key={o.id} className="ly-order">
              <InstrumentMark symbol={o.symbol} size={40} />
              <div className="nx-grow" style={{ display: "grid", gap: 2 }}>
                <span className="num-md">{o.symbol}</span>
                <span className="caption nx-num nx-muted">{o.text}</span>
              </div>
            </div>
          ))}
        </>
      ) : null}
      <Head title="Bot" />
      <Load name="Bot" as="rows" of={bots}>
        {bots.data?.items.length ? (
          <section className="nx-card" aria-label="Bot">
            {bots.data.items.map((b) => {
              const v = pythonBot(b, modeOf(desk));
              return (
                <div key={v.bot} className="nx-row" style={{ minHeight: 44 }}>
                  <BotBadge bot={v.bot} />
                  <StatusPill status={v.status} />
                  <span className="nx-grow" />
                  <Delta value={v.pnl} tone={v.tone ?? "flat"} />
                </div>
              );
            })}
          </section>
        ) : (
          <Empty>Belum ada bot yang diizinkan untuk pengguna ini.</Empty>
        )}
      </Load>
      <Load name="Performa" space={276} of={history}>
        <PerformanceCard {...perf} curve={line(perf.curve)} range={range} ranges={[...PERIODS]} onRange={(r) => setRange(r as Period)} />
        <Head title="Riwayat" />
        {byDay(closed, now).map((g) => (
          <section key={g.day} className="ly-day">
            <h3 className="caption nx-muted">{g.day}</h3>
            {g.rows.map(({ id: at, at: _, ...t }) => (
              <TradeRow key={at} {...t} />
            ))}
          </section>
        ))}
        {closed.length ? null : <Empty>Belum ada trade yang ditutup.</Empty>}
      </Load>
    </Screen>
  );
}
