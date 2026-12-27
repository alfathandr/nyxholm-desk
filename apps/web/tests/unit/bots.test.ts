import { describe, expect, it } from "vitest";
import { botOf, groupOf, isCustom, nameBot, shortOf } from "@/components/ui/bot-id";
import { presetOf } from "@/lib/desk/modal";
import { complete, hoursText, parseSchedule, scheduleText, writeSchedule } from "@/lib/desk/schedule";

describe("jadwal", () => {
  it.each([
    ["Mon-Fri 14:00-23:00", "Sen-Jum 14:00-23:00 WIB"],
    ["Mon,Wed 20:00-02:00", "Sen, Rab 20:00-02:00 WIB"],
    ["07:00-09:00", "Setiap hari 07:00-09:00 WIB"],
    ["Mon-Wed,Sat 07:00-09:00", "Sen-Rab, Sab 07:00-09:00 WIB"],
  ])("%s dibaca dan ditulis kembali sama", (text, shown) => {
    const s = parseSchedule(text)!;
    expect(writeSchedule(s)).toBe(text);
    expect(scheduleText(s)).toBe(shown);
  });
  it("rentang yang melewati Minggu, teks asing, dan jam yang sama", () => {
    expect(parseSchedule("Fri-Mon 07:00-09:00")!.days).toEqual([0, 4, 5, 6]);
    expect(parseSchedule("Foo 07:00-09:00")).toBeNull();
    expect(hoursText(["aneh"])).toBe("aneh");
    expect(hoursText([])).toBeNull();
    expect(complete({ days: [1], start: "07:00", end: "07:00" })).toBe(false);
    expect(complete({ days: [], start: "07:00", end: "08:00" })).toBe(false);
  });
});

it("preset modal mengikuti batas akun", () => {
  const caps = { risk: 100, loss: 1000, slots: 3 };
  expect([10, 20, 50, 100].map((n) => presetOf(n, caps))).toEqual([
    { risk: 0.5, loss: 1.5, slots: 1, capped: false },
    { risk: 1, loss: 3, slots: 1, capped: false },
    { risk: 1.5, loss: 4.5, slots: 1, capped: false },
    { risk: 2, loss: 6, slots: 2, capped: false },
  ]);
  expect(presetOf(100, { risk: 1, loss: 5, slots: 1 })).toEqual({ risk: 1, loss: 5, slots: 1, capped: true });
});

it("bot impor memakai namanya sendiri dan satu kelompok filter", () => {
  const id = "custom_0a1b2c3d";
  expect(botOf(id).name).toBe("Bot impor");
  nameBot(id, "Sweep Malam Hari");
  expect(botOf(id).name).toBe("Sweep Malam Hari");
  expect(shortOf(id)).toBe("Sweep Mala");
  expect(groupOf(id)).toBe("custom");
  expect(isCustom("custom")).toBe(false);
  expect(groupOf("mm_hunter")).toBe("mm_hunter");
});
