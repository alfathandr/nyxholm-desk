/** Preset ukuran lot cepat di QuickOrder, dapat disesuaikan per instrumen dan tersimpan di browser. */
import type { Symbol4 } from "@/components/ui/types";

export interface LotRule {
  minLot?: number;
  maxLot?: number;
  lotStep?: number;
}

const KEY = "nyxtrade.lot-presets";
const BASE = [0.01, 0.05, 0.1, 0.5] as const;
const MULT = [1, 2, 5, 10] as const;

function snap(value: number, min: number, max: number, step: number): number {
  const clamped = Math.min(max, Math.max(min, value));
  const steps = Math.round((clamped - min) / step);
  return Number(Math.min(max, Math.max(min, min + steps * step)).toFixed(6));
}

function rulesOf(rule: LotRule): [number, number, number] {
  const min = rule.minLot && rule.minLot > 0 ? rule.minLot : 0.01;
  const max = rule.maxLot && rule.maxLot >= min ? rule.maxLot : Math.max(200, min);
  const step = rule.lotStep && rule.lotStep > 0 ? rule.lotStep : 0.01;
  return [min, max, step];
}

export function defaultLotPresets(rule: LotRule = {}): number[] {
  const [min, max, step] = rulesOf(rule);
  const raw = min > 0.01 ? MULT.map((m) => min * m) : [...BASE];
  return [...new Set(raw.map((v) => snap(v, min, max, step)))].sort((a, b) => a - b);
}

export function sanitizeLotPresets(values: readonly number[], rule: LotRule = {}): number[] {
  const [min, max, step] = rulesOf(rule);
  const clean = [
    ...new Set(
      values
        .filter((v) => typeof v === "number" && Number.isFinite(v) && v > 0)
        .map((v) => snap(v, min, max, step)),
    ),
  ]
    .sort((a, b) => a - b)
    .slice(0, 4);
  return clean.length ? clean : defaultLotPresets(rule);
}

function readAll(): Partial<Record<Symbol4, number[]>> {
  try {
    const raw = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    return raw && typeof raw === "object" ? (raw as Partial<Record<Symbol4, number[]>>) : {};
  } catch {
    return {};
  }
}

export function loadLotPresets(sym: Symbol4, rule: LotRule = {}): number[] {
  const saved = readAll()[sym];
  return Array.isArray(saved) && saved.length ? sanitizeLotPresets(saved, rule) : defaultLotPresets(rule);
}

export function saveLotPresets(sym: Symbol4, values: readonly number[], rule: LotRule = {}): number[] {
  const next = sanitizeLotPresets(values, rule);
  try {
    localStorage.setItem(KEY, JSON.stringify({ ...readAll(), [sym]: next }));
  } catch {
    /* penyimpanan lokal bisa penuh atau terkunci di mode privat */
  }
  return next;
}

export function resetLotPresets(sym: Symbol4, rule: LotRule = {}): number[] {
  try {
    const rest = Object.fromEntries(Object.entries(readAll()).filter(([k]) => k !== sym));
    localStorage.setItem(KEY, JSON.stringify(rest));
  } catch {
    /* abaikan bila localStorage tidak tersedia */
  }
  return defaultLotPresets(rule);
}
