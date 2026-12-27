import { beforeEach, describe, expect, it, vi } from "vitest";
import { feedHealth } from "@/lib/desk/link";
import { defaultLotPresets, loadLotPresets, resetLotPresets, saveLotPresets, sanitizeLotPresets } from "@/lib/desk/lot-presets";
import { matchTerminalShortcut } from "@/lib/desk/shortcuts";

describe("preset ukuran lot cepat", () => {
  beforeEach(() => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
      clear: () => store.clear(),
    });
  });

  it("menyesuaikan preset bawaan dengan batas broker", () => {
    expect(defaultLotPresets({ minLot: 0.01, maxLot: 200, lotStep: 0.01 })).toEqual([0.01, 0.05, 0.1, 0.5]);
    expect(defaultLotPresets({ minLot: 0.1, maxLot: 5, lotStep: 0.1 })).toEqual([0.1, 0.2, 0.5, 1]);
  });

  it("menyimpan, merapikan, dan mereset preset per instrumen", () => {
    const rule = { minLot: 0.01, maxLot: 1, lotStep: 0.01 };
    expect(sanitizeLotPresets([0.2, 0.004, 2, 0.05, 0.05], rule)).toEqual([0.01, 0.05, 0.2, 1]);
    saveLotPresets("XAUUSD", [0.02, 0.04, 0.08, 0.15], rule);
    expect(loadLotPresets("XAUUSD", rule)).toEqual([0.02, 0.04, 0.08, 0.15]);
    expect(loadLotPresets("BTCUSD", rule)).toEqual([0.01, 0.05, 0.1, 0.5]);
    expect(resetLotPresets("XAUUSD", rule)).toEqual([0.01, 0.05, 0.1, 0.5]);
  });
});

describe("pintasan keyboard terminal", () => {
  it("memetakan timeframe dan aksi utama dengan benar", () => {
    expect(matchTerminalShortcut({ key: "1" })).toEqual({ kind: "tf", tf: "M1" });
    expect(matchTerminalShortcut({ key: "5" })).toEqual({ kind: "tf", tf: "H4" });
    expect(matchTerminalShortcut({ key: "a" })).toEqual({ kind: "alarm" });
    expect(matchTerminalShortcut({ key: "F" })).toEqual({ kind: "fullscreen" });
    expect(matchTerminalShortcut({ key: "p" })).toEqual({ kind: "preview" });
    expect(matchTerminalShortcut({ key: "?" })).toEqual({ kind: "help" });
    expect(matchTerminalShortcut({ key: "Escape" })).toEqual({ kind: "escape" });
  });

  it("mengabaikan tombol saat fokus di kolom ketik atau memakai modifier", () => {
    expect(matchTerminalShortcut({ key: "1", ctrlKey: true })).toBeNull();
    expect(matchTerminalShortcut({ key: "f", metaKey: true })).toBeNull();
    expect(matchTerminalShortcut({ key: "a", target: { tagName: "INPUT" } as unknown as EventTarget })).toBeNull();
    expect(matchTerminalShortcut({ key: "2", target: { tagName: "TEXTAREA" } as unknown as EventTarget })).toBeNull();
    expect(matchTerminalShortcut({ key: "Escape", target: { tagName: "INPUT" } as unknown as EventTarget })).toEqual({
      kind: "escape",
    });
  });
});

describe("indikator kesehatan feed langsung", () => {
  it("menampilkan status sambungan dan usia tick asli tanpa angka rekaan", () => {
    expect(feedHealth({ online: false, socket: "stopped", feedAgeMs: null, lastTickAt: 0 }, null, 1000).label).toBe("Offline");
    expect(feedHealth({ online: true, socket: "stopped", feedAgeMs: null, lastTickAt: 0 }, null, 1000).label).toBe("Terputus");
    expect(feedHealth({ online: true, socket: "retrying", feedAgeMs: null, lastTickAt: 0 }, null, 1000).tone).toBe("warn");
    expect(feedHealth({ online: true, socket: "open", feedAgeMs: null, lastTickAt: 0 }, null, 1000)).toMatchObject({
      tone: "up",
      label: "Live",
    });
    expect(feedHealth({ online: true, socket: "open", feedAgeMs: 120, lastTickAt: 1000 }, { ageMs: 120, isStale: false }, 1200)).toMatchObject({
      tone: "up",
      label: "320 ms",
    });
    expect(feedHealth({ online: true, socket: "open", feedAgeMs: 200, lastTickAt: 1000 }, { ageMs: 200, isStale: false }, 3000)).toMatchObject({
      tone: "warn",
      label: "2,2 dtk",
    });
    expect(feedHealth({ online: true, socket: "open", feedAgeMs: 6000, lastTickAt: 1000 }, { ageMs: 6000, isStale: true }, 1000)).toMatchObject({
      tone: "down",
      label: "6,0 dtk",
    });
  });
});
