"use client";

import type { ReactNode } from "react";
import { Icon } from "@/components/ui";
import type { TestPeriods } from "@/lib/api/types/bots";
import { inR, percent, PERIOD_TEXT } from "@/lib/desk/tests";

const DATE = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", timeZone: "Asia/Jakarta" });

export const Note = ({ warn, children }: { warn: boolean; children: ReactNode }) =>
  warn ? (
    <p className="nx-note nx-note-warn">
      <Icon name="warning" size={18} />
      <span>{children}</span>
    </p>
  ) : (
    <p className="caption nx-muted">{children}</p>
  );

/** Rentang yang sama dibagi dua: 70% lama dan 30% baru. */
export function Parts({ p }: { p: TestPeriods }) {
  const v = PERIOD_TEXT[p.verdict];
  const cut = DATE.format(new Date(p.splitAt));
  return (
    <div className="nx-form" role="group" aria-label="Dua periode">
      <h3 className="label">Dua periode</h3>
      <dl className="nx-stats">
        {(
          [
            [`Sebelum ${cut}`, p.first],
            [`Sejak ${cut}`, p.second],
          ] as const
        ).map(([name, s]) => (
          <div key={name}>
            <dt className="caption nx-muted">{name}</dt>
            <dd className="num-sm nx-num">{inR(s.expectancyR)}</dd>
            <dd className="caption nx-muted nx-num">
              {s.trades} trade, menang {percent(s.winRate)}
            </dd>
          </div>
        ))}
      </dl>
      <Note warn={v.warn}>{v.text}</Note>
    </div>
  );
}
