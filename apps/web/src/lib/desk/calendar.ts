import type { EventRowProps } from "@/components/ui/types";
import type { TradingCalendarEvent } from "@/lib/api/types/trading";
import { clock, duration, tradingDayStart } from "@/lib/format";

const DAY = 86_400_000;
const shortDate = new Intl.DateTimeFormat("id-ID", { timeZone: "Asia/Jakarta", day: "numeric", month: "short" });
export type CalendarView = EventRowProps & { id: string };
export function calendar(events: TradingCalendarEvent[], now: number, max = 6): CalendarView[] {
  const end = tradingDayStart(now) + DAY;
  return events
    .filter((e) => e.time * 1000 > now - 3_600_000)
    .sort((a, b) => a.time - b.time)
    .slice(0, max)
    .map((e) => {
      const at = e.time * 1000;
      const left = Math.floor((at - now) / 1000);
      return {
        id: `${e.source}-${e.time}-${e.name}`,
        time: clock(at),
        title: e.name,
        detail: at >= end ? `${e.source} · ${shortDate.format(at)}` : e.source,
        eta: left <= 0 ? "Sudah rilis" : `${duration(left).split(" ").slice(0, 2).join(" ")} lagi`,
      };
    });
}
