/** Jurnal contoh. Hitungannya diringkas; hitungan sebenarnya ada di engine dan diuji di sana. */
import type { GroupName, Journal, JournalDetail, JournalGroup, JournalTrade } from "../../src/lib/api/types/journal.ts";

const WIB = 7 * 3_600_000;
const wib = (at: number) => new Date(at + WIB).toISOString();
export const dayOf = (iso: string) => wib(Date.parse(iso)).slice(0, 10);
/** Tanggal tertentu di bulan lalu, jam WIB. */
export function lastMonth(day: number, hour: number): number {
  const now = new Date(Date.now() + WIB);
  return Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1, day, hour) - WIB;
}
const trade = (id: string, opened: number, minutes: number, over: Partial<JournalDetail>): JournalDetail => ({
  positionId: id,
  instrument: "XAUUSD",
  side: "buy",
  volume: "0.01",
  entryPrice: "4460.00",
  exitPrice: "4470.00",
  openedAt: new Date(opened).toISOString(),
  closedAt: new Date(opened + minutes * 60_000).toISOString(),
  durationSeconds: minutes * 60,
  gross: "10.00",
  commission: "0.00",
  swap: "0.00",
  net: "10.00",
  exitReason: "TP_HIT",
  closes: 1,
  origin: "MANUAL",
  botId: "manual",
  botName: "Manual",
  entryReason: null,
  firstStopLoss: "4455.00",
  firstTakeProfit: "4470.00",
  lastStopLoss: "4455.00",
  lastTakeProfit: "4470.00",
  r: 2,
  best: { price: "4471.00", money: "11.00", r: 2.2 },
  worst: { price: "4457.50", money: "2.50", r: 0.5 },
  watched: true,
  session: "london",
  flags: [],
  note: "",
  rating: null,
  tags: [],
  changes: [],
  ...over,
});
const LOSS: Partial<JournalDetail> = {
  exitPrice: "4452.00",
  gross: "-8.00",
  net: "-8.00",
  r: -1.6,
  exitReason: "MANUAL_CLOSE",
  flags: ["SL_WIDENED", "GAVE_BACK", "BIG_LOSS"],
  best: { price: "4466.00", money: "6.00", r: 1.2 },
  worst: { price: "4451.00", money: "9.00", r: 1.8 },
  lastStopLoss: "4448.00",
};
export const journal = (): { trades: JournalDetail[]; days: Record<string, string> } => ({
  days: { [dayOf(new Date(lastMonth(5, 12)).toISOString())]: "Pasar tenang, ikut rencana." },
  trades: [
    trade("7001", Date.now() - 40 * 60_000, 39, { flags: ["GOOD_R"] }),
    trade("7002", lastMonth(12, 21), 200, {
      ...LOSS,
      changes: [
        { at: new Date(lastMonth(12, 22)).toISOString(), field: "sl", from: "4455.00", to: "4448.00" },
        { at: new Date(lastMonth(12, 23)).toISOString(), field: "tp", from: "4470.00", to: null },
      ],
      session: "ny",
      note: "Masuk karena takut ketinggalan.",
      rating: 2,
      tags: ["FOMO"],
    }),
    trade("7003", lastMonth(12, 15), 30, {}),
    trade("7004", lastMonth(6, 16), 45, {
      botId: "mm_hunter",
      botName: "MM Hunter",
      origin: "PYTHON_BOT",
      entryReason: "Sweep likuiditas di bawah low sesi Asia, lalu reclaim.",
    }),
    trade("7005", lastMonth(6, 15), 25, {
      instrument: "BTCUSD",
      side: "sell",
      entryPrice: "97240.00",
      exitPrice: "96905.00",
      firstStopLoss: null,
      firstTakeProfit: null,
      best: null,
      worst: null,
      watched: false,
      r: null,
      gross: "3.35",
      net: "2.95",
      commission: "0.40",
    }),
    trade("7006", lastMonth(5, 16), 60, {}),
  ],
});

const net = (t: JournalTrade) => Number(t.net);
const sum = (l: JournalTrade[], f = net) => l.reduce((a, t) => a + f(t), 0);
const mean = (l: number[]) => (l.length ? l.reduce((a, b) => a + b, 0) / l.length : null);
const fixed = (n: number | null) => (n === null ? null : n.toFixed(2));
function group(list: JournalTrade[], key: (t: JournalTrade) => string | null): JournalGroup[] {
  const by = new Map<string, JournalTrade[]>();
  for (const t of list) {
    const k = key(t);
    if (k !== null) by.set(k, [...(by.get(k) ?? []), t]);
  }
  return [...by]
    .map(([k, l]) => ({ key: k, trades: l.length, wins: l.filter((t) => net(t) > 0).length, net: sum(l).toFixed(2), averageR: mean(l.flatMap((t) => t.r ?? [])) }))
    .sort((a, b) => Number(b.net) - Number(a.net));
}
export function readJournal(s: ReturnType<typeof journal>, q: URLSearchParams): Journal {
  const [from, to] = [q.get("from") ?? "0", q.get("to") ?? "9"];
  const every = s.trades.filter((t) => dayOf(t.closedAt) >= from && dayOf(t.closedAt) <= to);
  const want = (k: string, v: string) => !q.get(k) || q.get(k) === v;
  const list = every.filter(
    (t) => want("instrument", t.instrument) && want("bot", t.botId) && want("result", net(t) > 0 ? "win" : "loss") && (!q.get("tag") || t.tags.includes(q.get("tag")!)),
  );
  const [wins, losses] = [list.filter((t) => net(t) > 0), list.filter((t) => net(t) < 0)];
  let run = 0;
  const curve = [0, ...[...list].reverse().map((t) => (run += net(t)))];
  const [offset, limit] = [Number(q.get("offset") ?? 0), Number(q.get("limit") ?? 50)];
  const noted = list.length === every.length ? Object.keys(s.days).filter((d) => d >= from && d <= to) : [];
  const days = [...new Set([...list.map((t) => dayOf(t.closedAt)), ...noted])].sort().reverse();
  const hold = (l: JournalTrade[]) => mean(l.flatMap((t) => t.durationSeconds ?? []));
  const groups: Record<GroupName, JournalGroup[]> = {
    bot: group(list, (t) => t.botId),
    instrument: group(list, (t) => t.instrument),
    side: group(list, (t) => t.side),
    session: group(list, (t) => t.session),
    weekday: group(list, (t) => ["sun", "mon", "tue", "wed", "thu", "fri", "sat"][new Date(Date.parse(t.openedAt!) + WIB).getUTCDay()]!),
    hour: group(list, (t) => String(Math.floor(Number(wib(Date.parse(t.openedAt!)).slice(11, 13)) / 3) * 3).padStart(2, "0")),
    exit: group(list, (t) => t.exitReason),
    tag: group(list, (t) => t.tags[0] ?? null),
  };
  return {
    currency: "USD",
    since: s.trades.at(-1)?.closedAt ?? null,
    upToDate: true,
    summary: {
      trades: list.length,
      wins: wins.length,
      losses: losses.length,
      net: sum(list).toFixed(2),
      gross: sum(list, (t) => Number(t.gross)).toFixed(2),
      commission: sum(list, (t) => Number(t.commission)).toFixed(2),
      swap: "0.00",
      winRate: list.length ? wins.length / list.length : null,
      profitFactor: losses.length ? sum(wins) / -sum(losses) : null,
      expectancy: fixed(mean(list.map(net))),
      averageWin: fixed(mean(wins.map(net))),
      averageLoss: fixed(mean(losses.map(net))),
      averageR: mean(list.flatMap((t) => t.r ?? [])),
      tradesWithR: list.filter((t) => t.r !== null).length,
      largestWin: wins.length ? Math.max(...wins.map(net)).toFixed(2) : null,
      largestLoss: losses.length ? Math.min(...losses.map(net)).toFixed(2) : null,
      maxDrawdown: "8.00",
      longestWins: 4,
      longestLosses: losses.length,
      averageSecondsWin: hold(wins),
      averageSecondsLoss: hold(losses),
      curve: list.length ? curve : [],
      groups,
    },
    insights:
      list.length < 5
        ? []
        : [
            { code: "PAYOFF", good: true, needed: 0.48, winRate: wins.length / list.length, averageWin: "8.59", averageLoss: "-8.00" },
            { code: "GROUP", by: "session", ...groups.session[0]!, good: true },
            { code: "GAVE_BACK", good: false, trades: 2, wins: 0, net: "-16.00" },
          ],
    days: days.map((day) => {
      const l = list.filter((t) => dayOf(t.closedAt) === day);
      return { day, trades: l.length, wins: l.filter((t) => net(t) > 0).length, losses: l.filter((t) => net(t) < 0).length, net: sum(l).toFixed(2), note: noted.includes(day) ? s.days[day]! : "" };
    }),
    choices: {
      instruments: [...new Set(every.map((t) => t.instrument))],
      bots: [...new Map(every.map((t) => [t.botId, { botId: t.botId, botName: t.botName }])).values()],
      tags: [...new Set(every.flatMap((t) => t.tags))],
    },
    items: list.slice(offset, offset + limit).map(({ changes: _, ...t }) => t),
    nextOffset: offset + limit < list.length ? offset + limit : null,
  };
}
