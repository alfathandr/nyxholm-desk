"use client";

import { useState, type ReactNode } from "react";
import { BotRow, BotTile, Button, EventRow, InstrumentMark, PositionCard, Segmented, TradeRow } from "@/components/ui";
import type { Symbol4 } from "@/components/ui/types";
import { cx } from "@/components/ui/base";
import type { BotKey } from "@/lib/desk/account";
import { calendar } from "@/lib/desk/calendar";
import { useBusy } from "@/lib/desk/act";
import { cash, digitsOf, symbolOf } from "@/lib/desk/base";
import {
  useActiveSymbol,
  useAutopilot,
  useBots,
  useChart,
  useDesk,
  useHistory,
  useOrders,
  usePastOrders,
  usePositions,
} from "@/lib/desk/data";
import { clock, lot, price } from "@/lib/format";
import { byDay } from "@/lib/desk/orders";
import { closedOrder } from "@/lib/desk/share";
import { useBotViews, useCondition, useLock, useNow, usePending, usePositionViews, useTrades } from "@/lib/desk/views";
import { slots, useActions } from "./actions";
import { Empty, Load } from "./parts";
import { useUi } from "./ui-state";

/** Tanpa `two`, kartu disusun satu kolom mengikuti wadahnya. */
const Grid = ({ two, children }: { two?: boolean | undefined; children: ReactNode }) =>
  two ? <div className="ly-two is-cards">{children}</div> : children;

export function Positions({ two, bots, first, empty }: { two?: boolean; bots?: boolean; first?: Symbol4; empty: ReactNode }) {
  const { open } = useUi();
  const act = useActions();
  const busy = useBusy();
  const { lock, orderLock } = useCondition();
  const all = usePositionViews();
  const rows = all
    .filter((p) => !bots || (p.bot !== "manual" && p.bot !== "unknown"))
    .sort((a, b) => Number(b.symbol === first) - Number(a.symbol === first));
  return (
    <Load name="Posisi" as={bots ? "positions" : "position"} space={bots ? 142 : 198} of={usePositions()}>
      {rows.length ? (
        <Grid two={two}>
          {rows.map((view) => {
            const { id, raw: _raw, ...p } = view;
            return (
              <PositionCard
                key={id}
                {...p}
                {...(bots
                  ? { readOnly: true }
                  : {
                      locked: !!lock || busy.has(slots.position(id)),
                      slLocked: !!orderLock,
                      onEdit: () => open({ kind: "levels", id }),
                      onBreakeven: () => act.breakeven(view),
                      onClose: () => open({ kind: "close", id }),
                      onShare: () => open({ kind: "share", of: "position", id }),
                    })}
              />
            );
          })}
        </Grid>
      ) : (
        empty
      )}
    </Load>
  );
}

const MANY = [
  { which: "profit", label: "Tutup untung", title: "Tutup semua posisi yang untung?", keep: (n: number) => n > 0 },
  { which: "loss", label: "Tutup rugi", title: "Tutup semua posisi yang rugi?", keep: (n: number) => n < 0 },
  { which: "all", label: "Tutup semua", title: "Tutup semua posisi?", keep: () => true },
] as const;
/** Menutup banyak posisi sekaligus. Berbeda dari kill switch: bot, pending order, dan trading tidak disentuh. */
export function CloseMany({ small }: { small?: boolean }) {
  const { open } = useUi();
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.many);
  const desk = useDesk();
  const rows = usePositionViews();
  if (!rows.length) return null;
  return (
    <div className="nx-many" role="group" aria-label="Tutup banyak posisi">
      {MANY.map((m) => {
        const hit = rows.filter((p) => m.keep(Number(p.raw.floatingPnl)));
        const bots = hit.filter((p) => p.bot !== "manual" && p.bot !== "unknown").length;
        const total = hit.reduce((n, p) => n + Number(p.raw.floatingPnl), 0);
        return (
          <Button
            key={m.which}
            variant={m.which === "all" ? "sell-soft" : "neutral"}
            {...(small ? { size: "s" as const } : {})}
            disabled={!!lock || busy || !hit.length}
            onClick={() =>
              open({
                kind: "confirm",
                title: m.title,
                body: `Ditutup di harga pasar, di semua instrumen${bots ? ", termasuk posisi dari bot" : ""}. Bot tetap jalan dan pending order tetap menunggu.`,
                facts: [
                  { label: "Jumlah posisi", value: String(hit.length) },
                  ...(bots ? [{ label: "Dari bot", value: String(bots) }] : []),
                  { label: "PnL sekarang", value: cash(desk, total) },
                ],
                confirmLabel: m.label,
                run: () => act.closeMany(m.which),
              })
            }
          >
            {m.label}
          </Button>
        );
      })}
    </div>
  );
}

/** Saklar satu bot terkunci selama perubahannya belum dijawab server. */
function useBotLock() {
  const lock = useLock();
  const busy = useBusy();
  return (b: BotKey) => !!lock || busy.has(slots.bot(b));
}

export function BotTiles() {
  const { open } = useUi();
  const act = useActions();
  const locked = useBotLock();
  const views = useBotViews();
  return (
    <Load name="Bot" as="tiles" space={370} of={[useBots(), useAutopilot()]}>
      {views.length ? null : <Empty>Belum ada bot yang diizinkan untuk akun Anda.</Empty>}
      <div className="ly-two">
        {views.map((b) => (
          <BotTile
            key={b.bot}
            bot={b.bot}
            {...(b.mode ? { mode: b.mode } : {})}
            instruments={b.instruments}
            {...(b.aiGuard === undefined ? {} : { aiGuard: b.aiGuard })}
            {...(b.note ? { note: b.note } : {})}
            status={b.status}
            enabled={b.enabled}
            pnl={b.pnl}
            {...(b.tone ? { tone: b.tone } : {})}
            locked={locked(b.bot)}
            onToggle={(on) => act.toggleBot(b, on)}
            onOpen={() => open({ kind: "bot", bot: b.bot })}
          />
        ))}
      </div>
    </Load>
  );
}

/** Dengan `at`, hanya bot yang menyala di instrumen itu. */
export function BotRows({ at }: { at?: Symbol4 }) {
  const { open } = useUi();
  const act = useActions();
  const locked = useBotLock();
  const views = useBotViews().filter((b) => !at || (b.enabled && b.instruments.includes(at)));
  return (
    <Load name="Bot" as="bots" of={[useBots(), useAutopilot()]}>
      {views.map((b) => (
        <BotRow
          key={b.bot}
          bot={b.bot}
          {...(b.mode ? { mode: b.mode } : {})}
          instruments={b.instruments}
          {...(b.aiGuard === undefined ? {} : { aiGuard: b.aiGuard })}
          {...(b.note ? { note: b.note } : {})}
          status={b.status}
          enabled={b.enabled}
          pnl={b.pnl}
          {...(b.tone ? { tone: b.tone } : {})}
          locked={locked(b.bot)}
          onToggle={(on) => act.toggleBot(b, on)}
          onOpen={() => open({ kind: "bot", bot: b.bot })}
        />
      ))}
      {views.length ? null : (
        <div className="t-wide">
          <Empty>Belum ada bot yang aktif di instrumen ini.</Empty>
        </div>
      )}
    </Load>
  );
}

/** Terbaru di atas, dipisah per hari. `flat` untuk cuplikan pendek tanpa judul hari. */
export function Trades({ two, max, flat }: { two?: boolean; max?: number; flat?: boolean }) {
  const { open } = useUi();
  const items = useHistory().data?.items ?? [];
  const now = useNow(60_000);
  const rows = useTrades().slice(0, max ?? 50);
  const list = (part: typeof rows) => (
    <Grid two={two}>
      {part.map((view) => {
        const { id, at: _, ...t } = view;
        const share = closedOrder(view, items) ? { onShare: () => open({ kind: "share", of: "trade", id }) } : {};
        return <TradeRow key={id} {...t} {...share} />;
      })}
    </Grid>
  );
  return (
    <Load name="Riwayat" as="rows" of={useHistory()}>
      {rows.length ? (
        flat ? (
          list(rows)
        ) : (
          byDay(rows, now).map((g) => (
            <section key={g.day} className="ly-day">
              <h3 className="caption nx-muted">{g.day}</h3>
              {list(g.rows)}
            </section>
          ))
        )
      ) : (
        <Empty>Belum ada trade yang ditutup.</Empty>
      )}
    </Load>
  );
}

const STATE: Record<string, string> = {
  filled: "Terisi",
  partially_filled: "Terisi sebagian",
  canceled: "Dibatalkan",
  cancelled: "Dibatalkan",
  rejected: "Ditolak",
  expired: "Kedaluwarsa",
};
const REASON: Record<string, string> = {
  sl: "Stop Loss",
  tp: "Take Profit",
  so: "Stop out",
  margin_check_failed: "Margin tidak cukup",
  close_by: "Close By",
  dealer: "Dealer Exness",
  trading_server: "Server Exness",
  stock_split: "Stock split",
};
const TYPE: Record<string, string> = { market: "Market", limit: "Limit", stop: "Stop", sltp: "SL/TP" };
/** Semua order yang sudah selesai menurut Exness, termasuk yang dibatalkan dan ditolak. */
function PastOrders() {
  const past = usePastOrders();
  const desk = useDesk();
  const now = useNow(60_000);
  const rows = (past.data?.items ?? []).map((o) => ({ ...o, at: Date.parse(o.finishedAt ?? o.createdAt ?? "") || 0 }));
  return (
    <Load name="Riwayat order" as="rows" of={past}>
      {byDay(rows, now).map((g) => (
        <section key={g.day} className="ly-day">
          <h3 className="caption nx-muted">{g.day}</h3>
          {g.rows.map((o) => {
            const at = (v: string | null | undefined) => price(v, digitsOf(desk, o.instrument ?? "", v));
            const symbol = symbolOf(o.instrument);
            const text = [
              o.price ? `di ${at(o.price)}` : "",
              o.stopLoss ? `SL ${at(o.stopLoss)}` : "",
              o.takeProfit ? `TP ${at(o.takeProfit)}` : "",
              o.reason ? (REASON[o.reason] ?? "") : "",
            ].filter(Boolean);
            return (
              <div key={o.id} className="ly-order">
                {symbol ? <InstrumentMark symbol={symbol} size={36} /> : null}
                <div className="nx-grow" style={{ display: "grid", gap: 2 }}>
                  <span className="label nx-num">
                    {o.side ? (o.side === "buy" ? "Buy " : "Sell ") : ""}
                    {TYPE[o.orderType] ?? o.orderType} {o.volume ? `${lot(o.volume)} lot` : ""}
                  </span>
                  <span className="caption nx-num nx-muted">{text.join(" · ") || symbol || "-"}</span>
                </div>
                <div style={{ display: "grid", gap: 2, justifyItems: "end" }}>
                  <span className={cx("caption", o.state === "rejected" ? "nx-down" : "nx-text")}>{STATE[o.state] ?? o.state}</span>
                  <span className="caption nx-num nx-muted">{o.at ? clock(o.at) : "-"}</span>
                </div>
              </div>
            );
          })}
        </section>
      ))}
      {rows.length ? null : <Empty>Belum ada order yang selesai.</Empty>}
    </Load>
  );
}
export function History({ two }: { two?: boolean }) {
  const [kind, setKind] = useState<"trade" | "order">("trade");
  return (
    <div className="ly-col">
      <Segmented
        variant="quiet"
        size="s"
        label="Isi riwayat"
        options={[
          { value: "trade", label: "Trade" },
          { value: "order", label: "Order" },
        ]}
        value={kind}
        onChange={setKind}
      />
      {kind === "trade" ? <Trades {...(two ? { two } : {})} /> : <PastOrders />}
    </div>
  );
}

export function Pending({ wide, empty }: { wide?: boolean; empty?: ReactNode }) {
  const rows = usePending();
  const { screen, open } = useUi();
  const act = useActions();
  const lock = useLock();
  const busy = useBusy();
  const mobile = screen.layout === "mobile";
  return (
    <Load name="Order" as="rows" of={useOrders()}>
      {rows.map((o) => (
        <div key={o.id} className="ly-order" style={mobile ? { padding: 12 } : undefined}>
          <InstrumentMark symbol={o.symbol} size={mobile ? 40 : 36} />
          <div className={cx("nx-grow", wide && "nx-row")} style={wide ? { gap: 12 } : { display: "grid", gap: 2 }}>
            <span className="num-md">{o.symbol}</span>
            <span className={cx(wide ? "body" : "caption", "nx-num nx-muted")}>{o.text}</span>
          </div>
          <Button
            variant="neutral"
            {...(wide ? { size: "s" as const } : {})}
            disabled={!!lock || busy.has(slots.pending(o.id))}
            onClick={() => open({ kind: "order", id: o.id })}
          >
            Ubah
          </Button>
          <Button
            variant="neutral"
            {...(wide ? { size: "s" as const } : {})}
            disabled={!!lock}
            loading={busy.has(slots.pending(o.id))}
            onClick={() => void act.cancel(o.id, o.symbol)}
          >
            Batalkan
          </Button>
        </div>
      ))}
      {rows.length ? null : empty}
    </Load>
  );
}

/** Kalender ikut dalam jawaban candle instrumen aktif. */
export function Calendar() {
  const active = useActiveSymbol();
  const now = useNow(30_000);
  const chart = useChart(active ?? "XAUUSD", "M5");
  const source = chart.full?.economicCalendar;
  const rows = calendar(source?.events ?? [], now);
  return (
    <Load name="Kalender" as="rows" of={chart.query}>
      {rows.map(({ id, ...e }) => (
        <EventRow key={id} {...e} />
      ))}
      {rows.length ? null : (
        <Empty>
          {!source || source.status === "unavailable" ? "Sumber kalender sedang tidak tersedia." : "Tidak ada rilis terdekat."}
        </Empty>
      )}
    </Load>
  );
}
