import { describe, expect, it } from "vitest";
import { changeText, headline, insightText, lead, monthDays, monthText, moveMonth, shortMoney, story, toCsv, today } from "@/lib/desk/journal";
import { journal, readJournal } from "../mock/journal";

const [good, bad, , bot, old] = journal().trades as ReturnType<typeof journal>["trades"];
const summary = readJournal(journal(), new URLSearchParams()).summary;

describe("cerita satu trade", () => {
  it("menyebut masuk, perjalanan, dan hasil", () => {
    const text = story({ ...good!, openedAt: "2026-01-05T07:00:00Z" }, "USD").join(" ");
    expect(text).toContain("Buy 0,01 lot XAUUSD di 4.460,00, Senin");
    expect(text).toContain("5 Januari 14:00 WIB");
    expect(text).toContain("Stop Loss awal 4.455,00, Take Profit awal 4.470,00.");
    expect(text).toContain("sempat untung +$11,00 (+2,20R) dan sempat minus -$2,50 (-0,50R)");
    expect(text).toContain("Kena Take Profit di 4.470,00 setelah 39 mnt. Hasil bersih +$10,00, atau +2,00R.");
  });
  it("yang tidak tercatat disebut tidak tercatat, bukan tanpa Stop Loss", () => {
    expect(story(old!, "USD")[1]).toBe("Stop Loss awal tidak tercatat, Take Profit awal tidak tercatat.");
    expect(story({ ...old!, watched: true }, "USD")[1]).toBe("Tanpa Stop Loss, tanpa Take Profit.");
    expect(story(old!, "USD")).toHaveLength(3);
  });
  it("perubahan SL dan TP terbaca", () => {
    expect(bad!.changes.map((c) => changeText(bad!, c))).toEqual(["Stop Loss 4.455,00 menjadi 4.448,00", "Take Profit 4.470,00 dilepas"]);
    expect(changeText(bad!, { at: "", field: "sl", from: null, to: "4450.00" })).toBe("Stop Loss dipasang di 4.450,00");
  });
});

it("ringkasan dan temuan ditulis sebagai kalimat", () => {
  expect(headline(summary, "USD")).toBe("6 trade: 5 menang, 1 kalah. Rata-rata +$5,83 per trade setelah biaya.");
  expect(headline({ ...summary, trades: 0 }, "USD")).toContain("Belum ada trade");
  expect(insightText({ code: "GROUP", by: "hour", key: "21", trades: 5, wins: 1, net: "-12.00", averageR: null, good: false }, "USD")).toBe(
    "Hasil terlemah di jam 21:00-24:00 WIB: -$12,00 dari 5 trade, 1 menang.",
  );
  expect(insightText({ code: "PAYOFF", good: false, needed: 0.6667, winRate: 0.5, averageWin: "10.00", averageLoss: "-20.00" }, "USD")).toContain(
    "win rate harus di atas 67% supaya hasilnya untung. Sekarang 50%.",
  );
});

it("kalender memakai hari WIB dan minggu mulai Senin", () => {
  expect(today(Date.parse("2026-12-31T17:30:00Z"))).toBe("2027-01-01");
  expect([moveMonth("2026-01", -1), moveMonth("2026-12", 1)]).toEqual(["2025-12", "2027-01"]);
  expect([monthDays("2028-02").length, lead("2026-02"), monthText("2026-02")]).toEqual([29, 6, "Februari 2026"]);
  expect([shortMoney("5.25"), shortMoney("-48.40"), shortMoney("0.00")]).toEqual(["+5,3", "-48", "0,0"]);
});

it("CSV aman dibuka di Excel dan memuat semua kolom", () => {
  const note = '=HYPERLINK("x"), lalu\nbaris dua';
  const text = toCsv([{ ...bot!, note, tags: ["+1"] }, bad!], "USD");
  const lines = text.slice(1).split("\r\n");
  expect(text.charCodeAt(0)).toBe(0xfeff);
  expect(lines[0]!.split(",")).toHaveLength(26);
  expect(lines[1]).toContain(`'+1,"'=HYPERLINK(""x""), lalu\nbaris dua"`);
  expect(lines[2]).toContain("-8.00,USD,-1.6");
});
