"use client";

import { useState } from "react";
import { Button, IconButton, Stepper, Switch } from "@/components/ui";
import type { Symbol4 } from "@/components/ui/types";
import { fixed } from "@/lib/decimal";
import { rung, waiting } from "@/lib/desk/alarms";
import { useBusy } from "@/lib/desk/act";
import { digitsOf, STOP } from "@/lib/desk/base";
import { useAlarms, useDesk, useInstruments } from "@/lib/desk/data";
import { useLock } from "@/lib/desk/views";
import { clock, price } from "@/lib/format";
import { slots, useActions } from "./actions";
import { Load } from "./parts";

const DONE = 5;
/** Alarm harga dan peringatan margin. Keduanya dijaga server, jadi tetap bekerja saat aplikasi tertutup. */
export function Alarms({ sym }: { sym: Symbol4 }) {
  const q = useAlarms();
  const desk = useDesk();
  const act = useActions();
  const lock = useLock();
  const busy = useBusy();
  const { digits, quote } = useInstruments().find((i) => i.symbol === sym)!;
  const [own, setOwn] = useState<{ sym: Symbol4; at: number } | null>(null);
  const at = own?.sym === sym ? own.at : (quote?.bid ?? 0) + STOP[sym];
  const list = waiting(q.data?.items);
  const done = rung(q.data?.items).slice(0, DONE);
  const adding = busy.has(slots.alarm("baru"));
  const row = (a: (typeof list)[number]) => {
    const text = price(a.price, digitsOf(desk, a.instrument, a.price));
    return (
      <div key={a.id} className="ly-row nx-row">
        <span className="nx-grow">
          <span className="label nx-num">
            {a.instrument} {text}
          </span>
          <span className="caption nx-muted" style={{ display: "block" }}>
            {a.triggeredAt ? `Tercapai ${clock(a.triggeredAt)} WIB` : a.direction === "above" ? "Saat harga naik ke sini" : "Saat harga turun ke sini"}
          </span>
        </span>
        <IconButton
          variant="ghost"
          icon="trash"
          label={`Hapus alarm ${a.instrument} ${text}`}
          disabled={!!lock || busy.has(slots.alarm(a.id))}
          onClick={() => void act.removeAlarm(a.id)}
        />
      </div>
    );
  };
  return (
    <>
      <section className="nx-card" aria-label="Alarm harga">
        <h3 className="heading">Alarm harga {sym}</h3>
        <Stepper
          label="Harga alarm"
          value={at}
          onChange={(n) => setOwn({ sym, at: n })}
          max={1e6}
          step={10 ** -digits * 10}
          digits={digits}
          disabled={!!lock || adding}
        />
        <Button
          block
          icon="alarm"
          loading={adding}
          disabled={!!lock || adding || !quote}
          onClick={() => void act.addAlarm(sym, fixed(at, digits)).then((ok) => ok && setOwn(null))}
        >
          Pasang alarm
        </Button>
        <p className="caption nx-muted">
          {lock ?? "Garisnya muncul di chart dan bisa digeser. Alarm berbunyi sekali di layar dan WhatsApp, mengikuti harga Bid."}
        </p>
        <Load name="Alarm" as="lines" of={q}>
          {list.map(row)}
          {done.length ? <h4 className="label nx-muted">Sudah tercapai</h4> : null}
          {done.map(row)}
        </Load>
      </section>
      {q.data ? <Margin key={String(q.data.marginLevelPct)} level={q.data.marginLevelPct} /> : null}
    </>
  );
}

const LEVEL = 150;
function Margin({ level }: { level: number | null }) {
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.marginAlarm);
  const [v, set] = useState(level);
  const off = !!lock || busy;
  return (
    <section className="nx-card" aria-label="Peringatan margin">
      <h3 className="heading">Peringatan margin</h3>
      <Switch
        label="Beri tahu saat margin menipis"
        hint={v === null ? "Mati. Tidak ada peringatan sebelum stop out." : "Dikirim di batas ini, dan sekali lagi di batas margin call Exness."}
        checked={v !== null}
        onChange={(on) => set(on ? (level ?? LEVEL) : null)}
        disabled={off}
      />
      {v === null ? null : <Stepper label="Batas level margin" unit="%" min={10} max={10_000} step={10} value={v} onChange={set} disabled={off} />}
      <p className="caption nx-muted">
        Harga yang bergerak cepat bisa mencapai stop out sebelum peringatan sampai.
      </p>
      <Button variant="neutral" block loading={busy} disabled={off || v === level} onClick={() => void act.setMarginAlarm(v)}>
        Simpan peringatan
      </Button>
    </section>
  );
}
