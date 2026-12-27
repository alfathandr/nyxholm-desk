"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { BalanceHero, BotBadge, Delta, Icon, InstrumentMark, ModeTag, PerformanceCard, PositionCard, StatusPill, TradeRow } from "@/components/ui";
import { Rules } from "@/components/layar/custom-bots";
import { Empty, Head, Load } from "@/components/layar/parts";
import { userDesk, usersApi } from "@/lib/api/auth";
import { cumulative, heroView, performance, PERIODS, periodStart, pythonBot, trades, type Period } from "@/lib/desk/account";
import { modeOf, usd, type Desk } from "@/lib/desk/base";
import { tone } from "@/lib/format";
import type { CustomBot } from "@/lib/api/types/bots";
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
  /* Engine pengguna yang tidak punya bot impor tidak perlu ditanya aturannya. */
  const imported = !!bots.data?.items.some((b) => b.custom);
  const rules = useQuery({ queryKey: key("custom"), queryFn: ({ signal }) => api.custom(signal), enabled: imported });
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
            {bots.data.items.map((b, i) => {
              const v = pythonBot(b, modeOf(desk));
              return (
                <div key={v.bot} role="group" aria-label={b.botName} className="ly-row" style={{ display: "grid", gap: 8, ...(i ? {} : { border: 0 }) }}>
                  <div className="nx-row">
                    <BotBadge bot={v.bot} />
                    <span className="nx-grow" />
                    <StatusPill status={v.status} />
                  </div>
                  <dl className="nx-facts nx-facts-3">
                    {(
                      [
                        ["PnL hari ini", usd(b.todayRealizedPnlUsd), b.todayRealizedPnlUsd],
                        ["Floating", usd(b.todayFloatingPnlUsd), b.todayFloatingPnlUsd],
                        [v.monthSince ? `PnL sejak ${v.monthSince}` : "PnL bulan ini", usd(b.monthRealizedPnlUsd), b.monthRealizedPnlUsd],
                      ] as const
                    ).map(([label, value, n]) => (
                      <div key={label}>
                        <dt className="caption nx-muted">{label}</dt>
                        <dd>
                          <Delta value={value} tone={tone(n)} />
                        </dd>
                      </div>
                    ))}
                  </dl>
                  {v.schedule ? <span className="caption nx-muted">Jadwal: {v.schedule}</span> : null}
                  {b.custom ? <BotRulesOf bot={rules.data?.items.find((x) => x.botId === b.botId)} /> : null}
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
        <Head title="Riwayat" more="Buka jurnal" href={`/pengguna/${encodeURIComponent(id)}/jurnal`} />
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

function BotRulesOf({ bot }: { bot: CustomBot | undefined }) {
  const [on, setOn] = useState(false);
  if (!bot) return null;
  return (
    <>
      <button type="button" className="nx-rowbtn label" aria-expanded={on} onClick={() => setOn(!on)}>
        <span className="nx-grow">Aturan bot</span>
        <Icon name="right" size={16} />
      </button>
      {on ? <Rules list={bot.usable ? bot.summary : ["Aturan bot ini tidak cocok lagi dengan versi server."]} /> : null}
    </>
  );
}
