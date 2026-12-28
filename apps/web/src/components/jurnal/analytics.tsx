"use client";

import { useMemo, useState } from "react";
import { BotBadge, Delta, Segmented } from "@/components/ui";
import { cx, useWidth } from "@/components/ui/base";
import type { Journal, JournalTrade } from "@/lib/api/types/journal";
import { groupLabel, maker, shortMoney } from "@/lib/desk/journal";
import { botBoardOf, excursionNotes, excursionOf, heatmapOf, WIB_DAYS, WIB_HOURS } from "@/lib/desk/journal-analytics";
import { EMPTY, money, percent, price, rMultiple, tone, toNumber } from "@/lib/format";

/** Grafik sebaran MAE vs MFE: seberapa jauh harga sempat melawan dibanding sempat untung. */
export function ExcursionCard({
  journal: { summary, currency },
  items,
  onOpen,
}: {
  journal: Journal;
  items: readonly JournalTrade[];
  onOpen: (id: string) => void;
}) {
  const ex = useMemo(() => excursionOf(summary, items), [summary, items]);
  const [unit, setUnit] = useState<"r" | "money">(() => (ex.countR > 0 ? "r" : "money"));
  const [pick, setPick] = useState<string | null>(null);
  const [ref, width] = useWidth(520);

  if (!summary.trades) return null;

  const mode = unit === "r" && ex.countR > 0 ? "r" : "money";
  const plotted = ex.points.flatMap((p) => {
    const x = mode === "r" ? p.maeR : toNumber(p.maeMoney);
    const y = mode === "r" ? p.mfeR : toNumber(p.mfeMoney);
    if (x === null || y === null) return [];
    const net = toNumber(p.net) ?? 0;
    return [{ ...p, x: Math.max(0, x), y: Math.max(0, y), win: net > 0, loss: net < 0 }];
  });

  const maxX = Math.max(mode === "r" ? 1.5 : 1, ...plotted.map((p) => p.x)) * 1.12;
  const maxY = Math.max(mode === "r" ? 2 : 1, ...plotted.map((p) => p.y)) * 1.12;
  const padL = 36;
  const padR = 12;
  const padT = 10;
  const padB = 24;
  const h = 188;
  const innerW = Math.max(120, width - padL - padR);
  const innerH = h - padT - padB;
  const toX = (v: number) => padL + (v / maxX) * innerW;
  const toY = (v: number) => padT + (1 - v / maxY) * innerH;
  const diag = Math.min(maxX, maxY);
  const active = plotted.find((p) => p.positionId === pick) ?? null;
  const notes = excursionNotes(ex);
  const fmtAxis = (v: number) => (mode === "r" ? `${price(v, 1)}R` : shortMoney(String(v)));

  return (
    <section className="nx-card" aria-label="Analisis MAE dan MFE">
      <div className="nx-row" style={{ flexWrap: "wrap" }}>
        <div className="nx-grow">
          <h2 className="heading">MAE vs MFE</h2>
          <p className="caption nx-muted" style={{ margin: 0 }}>
            Sumbu bawah: rugi terdalam sebelum exit (MAE). Sumbu kiri: untung tertinggi (MFE).
          </p>
        </div>
        {ex.countR > 0 ? (
          <Segmented
            variant="quiet"
            size="s"
            label="Satuan MAE MFE"
            options={[
              { value: "r", label: "Satuan R" },
              { value: "money", label: currency || "Nominal" },
            ]}
            value={mode}
            onChange={(v) => setUnit(v as "r" | "money")}
          />
        ) : null}
      </div>

      {plotted.length ? (
        <>
          <div ref={ref} className="jr-scatter">
            <svg width={width} height={h} viewBox={`0 0 ${width} ${h}`} role="img" aria-label="Grafik sebaran MAE dibanding MFE">
              {/* Garis grid 0, tengah, puncak */}
              {[0, 0.5, 1].map((t) => {
                const yv = maxY * t;
                const y = toY(yv);
                return (
                  <g key={`y-${t}`}>
                    <line x1={padL} x2={width - padR} y1={y} y2={y} stroke="var(--line)" />
                    <text x={padL - 6} y={y + 3} textAnchor="end" fontSize="10" fill="var(--text-muted)">
                      {fmtAxis(yv)}
                    </text>
                  </g>
                );
              })}
              {[0, 0.5, 1].map((t) => {
                const xv = maxX * t;
                const x = toX(xv);
                return (
                  <g key={`x-${t}`}>
                    <line x1={x} x2={x} y1={padT} y2={h - padB} stroke="var(--line)" />
                    <text x={x} y={h - 6} textAnchor="middle" fontSize="10" fill="var(--text-muted)">
                      {fmtAxis(xv)}
                    </text>
                  </g>
                );
              })}
              {/* Garis referensi MFE = MAE */}
              <line
                x1={toX(0)}
                y1={toY(0)}
                x2={toX(diag)}
                y2={toY(diag)}
                stroke="var(--line-strong)"
                strokeDasharray="3 4"
              />
              {/* Garis 1R saat mode R */}
              {mode === "r" && maxX >= 1 ? (
                <line x1={toX(1)} x2={toX(1)} y1={padT} y2={h - padB} stroke="var(--down)" strokeOpacity="0.35" strokeDasharray="2 3" />
              ) : null}
              {mode === "r" && maxY >= 1 ? (
                <line x1={padL} x2={width - padR} y1={toY(1)} y2={toY(1)} stroke="var(--up)" strokeOpacity="0.35" strokeDasharray="2 3" />
              ) : null}
              {plotted.map((p) => {
                const cxPos = toX(p.x);
                const cyPos = toY(p.y);
                const isSel = active?.positionId === p.positionId;
                const fill = p.win ? "var(--up)" : p.loss ? "var(--down)" : "var(--text-muted)";
                return (
                  <circle
                    key={p.positionId}
                    cx={cxPos}
                    cy={cyPos}
                    r={isSel ? 6 : 4.2}
                    fill={fill}
                    fillOpacity={isSel ? 1 : 0.8}
                    stroke={isSel ? "var(--text)" : "var(--surface-1)"}
                    strokeWidth={isSel ? 1.5 : 1}
                    style={{ cursor: "pointer" }}
                    onMouseEnter={() => setPick(p.positionId)}
                    onClick={() => onOpen(p.positionId)}
                  >
                    <title>
                      {`${p.instrument} ${p.side === "buy" ? "Buy" : "Sell"} · Hasil ${money(p.net, currency, true)} · MAE ${fmtAxis(p.x)} · MFE ${fmtAxis(p.y)}`}
                    </title>
                  </circle>
                );
              })}
            </svg>
          </div>
          {active ? (
            <button type="button" className="jr-detail-bar caption nx-num" onClick={() => onOpen(active.positionId)}>
              <span>
                {active.instrument} {active.side === "buy" ? "Buy" : "Sell"} · MAE {fmtAxis(active.x)} · MFE {fmtAxis(active.y)}
              </span>
              <span className={`nx-${tone(active.net)}`}>{money(active.net, currency, true)} · Buka detail</span>
            </button>
          ) : (
            <p className="caption nx-muted" style={{ margin: 0 }}>
              Tekan titik untuk membuka detail trade. Titik hijau menang, titik merah kalah ({plotted.length} trade).
            </p>
          )}
          <dl className="jr-facts">
            <div>
              <dt className="caption nx-muted">MAE menang (rata-rata)</dt>
              <dd className="label nx-num">{ex.avgMaeWinR === null ? EMPTY : `-${price(ex.avgMaeWinR, 2)}R`}</dd>
            </div>
            <div>
              <dt className="caption nx-muted">MFE menang (rata-rata)</dt>
              <dd className="label nx-num">{ex.avgMfeWinR === null ? EMPTY : `+${price(ex.avgMfeWinR, 2)}R`}</dd>
            </div>
            <div>
              <dt className="caption nx-muted">Efisiensi profit</dt>
              <dd className="label nx-num">{ex.avgCapturePct === null ? EMPTY : percent(ex.avgCapturePct, false, 0)}</dd>
            </div>
            <div>
              <dt className="caption nx-muted">Sempat +1R lalu rugi</dt>
              <dd className="label nx-num">{ex.gaveBackCount} trade</dd>
            </div>
          </dl>
          {notes.map((line) => (
            <p key={line} className="caption nx-muted" style={{ margin: 0 }}>
              {line}
            </p>
          ))}
        </>
      ) : (
        <p className="body nx-muted" style={{ margin: 0 }}>
          Belum ada catatan harga tertinggi dan terendah selama posisi berjalan di rentang ini.
        </p>
      )}
    </section>
  );
}

/** Heatmap performa per hari × slot 3 jam WIB serta ringkasan sesi (Asia / London / New York). */
export function HeatmapCard({
  journal: { summary, currency },
  items,
}: {
  journal: Journal;
  items: readonly JournalTrade[];
}) {
  const map = useMemo(() => heatmapOf(summary, items), [summary, items]);
  const [selected, setSelected] = useState<string | null>(null);
  if (!summary.trades || !map.totalTrades) return null;

  const days = map.hasWeekend ? WIB_DAYS : WIB_DAYS.slice(0, 5);
  const sessions = summary.groups.session.filter((s) => s.key !== "off_hours");
  const picked = selected ? map.cells.get(selected) : null;
  const pickedDay = picked ? WIB_DAYS.find((d) => d.key === picked.weekday)?.full : null;

  return (
    <section className="nx-card" aria-label="Heatmap performa per sesi dan jam WIB">
      <div>
        <h2 className="heading">Heatmap sesi dan jam WIB</h2>
        <p className="caption nx-muted" style={{ margin: 0 }}>
          Hasil bersih menurut waktu buka posisi (WIB).
        </p>
      </div>
      {sessions.length ? (
        <div className="jr-sessions">
          {sessions.map((s) => {
            const wr = s.trades ? Math.round((s.wins / s.trades) * 100) : 0;
            return (
              <div key={s.key} className="jr-session">
                <span className="caption nx-muted">{groupLabel("session", s.key)}</span>
                <Delta value={money(s.net, currency, true)} tone={tone(s.net)} icon={false} />
                <span className="caption nx-muted nx-num">
                  {s.trades} trade · {wr}%
                </span>
              </div>
            );
          })}
        </div>
      ) : null}
      <div className="jr-heat-wrap">
        <div className="jr-heat" role="table" aria-label="Matriks hari dan jam WIB">
          <div className="jr-heat-row" role="row">
            <span role="columnheader" aria-label="Hari" />
            {WIB_HOURS.map((h) => (
              <span key={h} role="columnheader" className="caption nx-muted nx-num" style={{ textAlign: "center" }}>
                {h}
              </span>
            ))}
          </div>
          {days.map((d) => (
            <div key={d.key} className="jr-heat-row" role="row">
              <span className="caption nx-muted" role="rowheader">
                {d.short}
              </span>
              {WIB_HOURS.map((hr) => {
                const k = `${d.key}:${hr}`;
                const cell = map.cells.get(k);
                const netNum = cell ? (toNumber(cell.net) ?? 0) : 0;
                const intensity = cell && map.maxAbs > 0 ? Math.min(1, Math.max(0.22, Math.abs(netNum) / map.maxAbs)) : 0;
                const t = cell ? tone(cell.net) : null;
                const end = String(Number(hr) + 3).padStart(2, "0");
                const bg =
                  t === "up"
                    ? `color-mix(in srgb, var(--up) ${Math.round(intensity * 36)}%, var(--surface-2))`
                    : t === "down"
                      ? `color-mix(in srgb, var(--down) ${Math.round(intensity * 36)}%, var(--surface-2))`
                      : undefined;
                return (
                  <div key={k} role="cell" className="jr-heat-row">
                    <button
                      type="button"
                      disabled={!cell}
                      aria-pressed={selected === k}
                      className={cx("jr-heat-cell nx-num", t && `is-${t}`)}
                      style={bg ? { background: bg } : undefined}
                      title={cell ? `${d.full} ${hr}:00-${end}:00 WIB: ${money(cell.net, currency, true)} (${cell.trades} trade)` : `${d.full} ${hr}:00-${end}:00 WIB: belum ada trade`}
                      onClick={() => setSelected(selected === k ? null : k)}
                    >
                      {cell ? shortMoney(cell.net) : ""}
                    </button>
                  </div>
                );
              })}
            </div>
          ))}
        </div>
      </div>
      {picked && pickedDay ? (
        <p className="caption nx-num" style={{ margin: 0 }}>
          {pickedDay} {picked.hour}:00-{String(Number(picked.hour) + 3).padStart(2, "0")}:00 WIB:{" "}
          <span className={`nx-${tone(picked.net)}`}>{money(picked.net, currency, true)}</span> dari {picked.trades} trade (
          {picked.wins} menang, {Math.round((picked.wins / picked.trades) * 100)}%).
        </p>
      ) : (
        <p className="caption nx-muted" style={{ margin: 0 }}>
          Tekan kotak berwarna untuk melihat detail jam dan hari tersebut.
        </p>
      )}
    </section>
  );
}

/** Papan perbandingan berdampingan antara Manual, AI Autopilot, dan tiap Bot Python. */
export function BotCompareCard({
  journal: { summary, currency },
  items,
  activeBot,
  onFilterBot,
}: {
  journal: Journal;
  items: readonly JournalTrade[];
  activeBot?: string;
  onFilterBot: (botId: string | undefined) => void;
}) {
  const rows = useMemo(() => botBoardOf(summary, items), [summary, items]);
  if (!summary.trades || !rows.length) return null;

  return (
    <section className="nx-card" aria-label="Perbandingan performa per pembuat">
      <div>
        <h2 className="heading">Perbandingan pembuat</h2>
        <p className="caption nx-muted" style={{ margin: 0 }}>
          Manual, AI Autopilot, dan tiap bot Python berdampingan. Tekan baris untuk menyaring jurnal.
        </p>
      </div>
      <div className="jr-table-wrap" tabIndex={0} role="region" aria-label="Tabel perbandingan bot">
        <table className="jr-table">
          <thead>
            <tr className="caption nx-muted">
              <th align="left">Pembuat</th>
              <th align="right">Trade</th>
              <th align="right">Win rate</th>
              <th align="right">PF</th>
              <th align="right">Rata-rata R</th>
              <th align="right">Max DD</th>
              <th align="right">Hasil</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const selected = activeBot === r.botId;
              return (
                <tr
                  key={r.botId}
                  className={cx("jr-table-row", selected && "is-active")}
                  onClick={() => onFilterBot(selected ? undefined : r.botId)}
                >
                  <td>
                    <BotBadge bot={maker({ botId: r.botId })} compact />
                  </td>
                  <td align="right" className="nx-num">
                    {r.trades}
                  </td>
                  <td align="right" className="nx-num">
                    {r.winRate === null ? EMPTY : percent(r.winRate * 100, false, 0)}
                  </td>
                  <td align="right" className="nx-num">
                    {r.profitFactor === null ? EMPTY : price(r.profitFactor, 2)}
                  </td>
                  <td align="right" className="nx-num">
                    {rMultiple(r.averageR)}
                  </td>
                  <td align="right" className="nx-num nx-muted">
                    {money(r.maxDrawdown, currency)}
                  </td>
                  <td align="right" className={`nx-num nx-${tone(r.net)}`} style={{ fontWeight: 600 }}>
                    {money(r.net, currency, true)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
