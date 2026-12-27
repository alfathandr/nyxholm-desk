"use client";

import { useState } from "react";
import { Button, Icon, Switch } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { botOf } from "@/components/ui/bot-id";
import { TextField } from "@/components/ui/field";
import type { PythonBotId } from "@/lib/api/types/bots";
import type { BotKey } from "@/lib/desk/account";
import { useBusy } from "@/lib/desk/act";
import { useAutopilot, useBotConfig } from "@/lib/desk/data";
import { complete, DAYS, FRESH, parseSchedule, scheduleText, writeSchedule, type Schedule } from "@/lib/desk/schedule";
import { useLock } from "@/lib/desk/views";
import { slots, useActions } from "./actions";
import { CardHead, Load } from "./parts";
import { useUi } from "./ui-state";

/** Jam aktif satu bot. Di luar jam itu bot tidak membuka posisi baru, dan posisinya tetap dikelola. */
export function BotSchedule({ bot }: { bot: BotKey }) {
  const { close } = useUi();
  return (
    <section className="nx-card">
      <CardHead title={`Jadwal ${botOf(bot).name}`} close={close} label="Tutup panel" />
      {bot === "ai_autopilot" ? <AiHours /> : <PythonHours bot={bot as PythonBotId} />}
    </section>
  );
}

function PythonHours({ bot }: { bot: PythonBotId }) {
  const config = useBotConfig(bot);
  const act = useActions();
  const { panel } = useUi();
  const list = config.data?.filters.activeHoursWib ?? [];
  const now = parseSchedule(list[0] ?? "");
  const name = botOf(bot).name;
  return (
    <Load name="Jadwal" of={config}>
      {list.length > 1 ? (
        <p className="caption nx-muted">Bot ini punya {list.length} jadwal. Menyimpan di sini menggantinya dengan satu jadwal.</p>
      ) : null}
      <Hours
        key={list.join()}
        bot={bot}
        now={now}
        on={!!list.length}
        off="Mati. Bot memakai jam bawaan strateginya."
        hint={`Di luar jam ini ${name} tidak membuka posisi baru. Posisi yang terbuka tetap dikelola.`}
        save={(s) => act.saveBotConfig(bot, { filters: { activeHoursWib: s ? [writeSchedule(s)] : [] } }, `Jadwal ${name} tersimpan.`, panel)}
      />
    </Load>
  );
}

function AiHours() {
  const ai = useAutopilot();
  const act = useActions();
  const c = ai.data?.config;
  const now = c?.scheduleStartTime && c.scheduleEndTime ? { days: c.scheduleDays ?? [], start: c.scheduleStartTime, end: c.scheduleEndTime } : null;
  return (
    <Load name="Jadwal" of={ai}>
      <Hours
        key={JSON.stringify([c?.scheduleEnabled, now])}
        bot="ai_autopilot"
        now={now}
        on={!!c?.scheduleEnabled}
        off="Mati. AI Autopilot hanya mengikuti saklarnya."
        hint="AI Autopilot menyala dan mati sendiri mengikuti jam ini. Posisi yang terbuka saat jam berakhir tetap dikawal."
        save={(s) =>
          act.saveAiSchedule(
            s
              ? { scheduleEnabled: true, scheduleDays: s.days, scheduleStartTime: s.start, scheduleEndTime: s.end, scheduleTimezone: "Asia/Jakarta" }
              : { scheduleEnabled: false },
          )
        }
      />
    </Load>
  );
}

function Hours({
  bot,
  now,
  on,
  off,
  hint,
  save,
}: {
  bot: BotKey;
  now: Schedule | null;
  on: boolean;
  /** Keterangan saat jadwal mati. */
  off: string;
  hint: string;
  save: (s: Schedule | null) => Promise<boolean>;
}) {
  const lock = useLock();
  const busy = useBusy().has(slots.bot(bot));
  const [active, setActive] = useState(on);
  const [v, set] = useState<Schedule>(now?.days.length ? now : FRESH);
  const locked = !!lock || busy;
  const changed = active !== on || (active && (!now || writeSchedule(v) !== writeSchedule(now)));
  const ok = !active || complete(v);
  return (
    <div className="nx-form" role="group" aria-label={`Jadwal ${botOf(bot).name}`}>
      <Switch label="Pakai jadwal" hint={active ? hint : off} checked={active} onChange={setActive} disabled={locked} />
      {active ? (
        <>
          <div className="nx-field" role="group" aria-label="Hari">
            <span className="label">Hari</span>
            <div className="nx-days">
              {DAYS.map((d, i) => {
                const picked = v.days.includes(i);
                return (
                  <button
                    key={d}
                    type="button"
                    aria-pressed={picked}
                    className={cx("nx-chip", picked && "is-active")}
                    disabled={locked}
                    onClick={() => set({ ...v, days: picked ? v.days.filter((x) => x !== i) : [...v.days, i].sort() })}
                  >
                    {d}
                  </button>
                );
              })}
            </div>
          </div>
          <div className="ly-two">
            <TextField label="Mulai" type="time" value={v.start} onChange={(start) => set({ ...v, start })} disabled={locked} />
            <TextField label="Selesai" type="time" value={v.end} onChange={(end) => set({ ...v, end })} disabled={locked} />
          </div>
          <p className={cx("caption", ok ? "nx-muted" : "nx-warn")} role="status">
            {ok ? (
              `${scheduleText(v)}.${v.start > v.end ? " Selesai di hari berikutnya." : ""}`
            ) : (
              <>
                <Icon name="warning" size={14} /> {v.days.length ? "Isi jam mulai dan selesai yang berbeda." : "Pilih minimal satu hari."}
              </>
            )}
          </p>
        </>
      ) : null}
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button block loading={busy && changed} disabled={locked || !changed || !ok} onClick={() => void save(active ? v : null)}>
        Simpan jadwal
      </Button>
    </div>
  );
}
