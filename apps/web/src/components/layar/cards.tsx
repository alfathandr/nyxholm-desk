"use client";

import type { ReactNode } from "react";
import { BotRow, BotTile, Button, EventRow, InstrumentMark, PositionCard, TradeRow } from "@/components/ui";
import type { Symbol4 } from "@/components/ui/types";
import { cx } from "@/components/ui/base";
import type { BotKey } from "@/lib/desk/account";
import { calendar } from "@/lib/desk/calendar";
import { useBusy } from "@/lib/desk/act";
import { useActiveSymbol, useAutopilot, useBots, useChart, useHistory, useOrders, usePositions } from "@/lib/desk/data";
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

export function Pending({ wide, empty }: { wide?: boolean; empty?: ReactNode }) {
  const rows = usePending();
  const { screen } = useUi();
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
