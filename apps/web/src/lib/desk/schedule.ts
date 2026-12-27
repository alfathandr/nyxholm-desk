/** Jadwal bot: hari dan jam WIB. Engine menyimpannya sebagai teks, misalnya "Mon-Fri 14:00-23:00". */
export interface Schedule {
  /** 0 = Senin sampai 6 = Minggu. */
  days: number[];
  start: string;
  end: string;
}
export const DAYS = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"];
const CODE = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
export const ALL_DAYS = [0, 1, 2, 3, 4, 5, 6];
export const FRESH: Schedule = { days: [0, 1, 2, 3, 4], start: "14:00", end: "23:00" };

const TIME = /^([01]\d|2[0-3]):[0-5]\d$/;
export const complete = (s: Schedule) => s.days.length > 0 && TIME.test(s.start) && TIME.test(s.end) && s.start !== s.end;

export function parseSchedule(text: string): Schedule | null {
  const m = /^(?:(.+)\s+)?(\d\d:\d\d)-(\d\d:\d\d)$/.exec(text.trim());
  if (!m) return null;
  const at = (s: string) => CODE.findIndex((d) => d.toLowerCase() === s.trim().slice(0, 3).toLowerCase());
  const days = new Set<number>();
  for (const part of m[1]?.split(",") ?? []) {
    const [a, b] = part.split("-").map(at);
    if (a === undefined || a < 0 || (b !== undefined && b < 0)) return null;
    for (let d = a; ; d = (d + 1) % 7) {
      days.add(d);
      if (d === (b ?? a)) break;
    }
  }
  return { days: m[1] ? [...days].sort() : ALL_DAYS, start: m[2]!, end: m[3]! };
}
/** Hari yang berurutan ditulis sebagai rentang. */
function runs(days: number[], names: string[], join: string): string {
  const out: number[][] = [];
  for (const d of [...days].sort()) {
    const last = out.at(-1);
    if (last && last.at(-1) === d - 1) last.push(d);
    else out.push([d]);
  }
  return out.flatMap((r) => (r.length > 2 ? [`${names[r[0]!]}-${names[r.at(-1)!]}`] : r.map((d) => names[d]!))).join(join);
}
export const writeSchedule = (s: Schedule): string => `${s.days.length === 7 ? "" : `${runs(s.days, CODE, ",")} `}${s.start}-${s.end}`;
export const scheduleText = (s: Schedule): string =>
  `${s.days.length === 7 ? "Setiap hari" : runs(s.days, DAYS, ", ")} ${s.start}-${s.end} WIB`;
/** Teks yang tidak dikenali tampil apa adanya. */
export const hoursText = (list: string[] | undefined): string | null =>
  list?.length
    ? list.map((t) => (parseSchedule(t) ? scheduleText(parseSchedule(t)!) : t)).join("; ")
    : null;
