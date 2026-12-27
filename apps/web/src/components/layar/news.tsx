"use client";

import { useState } from "react";
import { Button, Icon, Stepper, Switch } from "@/components/ui";
import { botOf } from "@/components/ui/bot-id";
import type { BotConfig, PythonBotId } from "@/lib/api/types/bots";
import { useBusy } from "@/lib/desk/act";
import { useActiveSymbol, useBotConfig, useChart } from "@/lib/desk/data";
import { useLock } from "@/lib/desk/views";
import { slots, useActions } from "./actions";
import { CardHead, Load } from "./parts";
import { useUi } from "./ui-state";

/** Menahan entry baru di sekitar rilis berita berdampak tinggi. Bawaannya menyala. */
export function BotNews({ bot }: { bot: PythonBotId }) {
  const { close } = useUi();
  const config = useBotConfig(bot);
  const calendar = useChart(useActiveSymbol() ?? "XAUUSD", "M5").full?.economicCalendar;
  const f = config.data?.filters;
  return (
    <section className="nx-card">
      <CardHead title={`Jeda berita ${botOf(bot).name}`} close={close} label="Tutup panel" />
      <Load name="Jeda berita" of={config}>
        {calendar?.status === "unavailable" ? (
          <p className="nx-note nx-note-warn">
            <Icon name="warning" size={18} />
            <span>Kalender ekonomi sedang tidak tersedia di server, jadi bot belum bisa menjeda.</span>
          </p>
        ) : null}
        {f ? <News key={JSON.stringify(f)} bot={bot} now={f} /> : null}
      </Load>
    </section>
  );
}

const MINUTES = { min: 0, max: 240, step: 5, unit: "menit" };
function News({ bot, now }: { bot: PythonBotId; now: BotConfig["filters"] }) {
  const act = useActions();
  const { panel } = useUi();
  const lock = useLock();
  const busy = useBusy().has(slots.bot(bot));
  const saved = { pauseOnNews: now.pauseOnNews, newsMinutesBefore: now.newsMinutesBefore, newsMinutesAfter: now.newsMinutesAfter };
  const [v, set] = useState(saved);
  const name = botOf(bot).name;
  const off = !!lock || busy;
  const changed = JSON.stringify(v) !== JSON.stringify(saved);
  return (
    <div className="nx-form">
      <Switch
        label="Jeda saat berita besar"
        hint={v.pauseOnNews ? "Entry baru ditahan di sekitar jam rilis. Posisi yang terbuka tetap dikelola." : "Mati. Bot tetap membuka posisi saat berita rilis."}
        checked={v.pauseOnNews}
        onChange={(pauseOnNews) => set({ ...v, pauseOnNews })}
        disabled={off}
      />
      {v.pauseOnNews ? (
        <>
          <Stepper label="Mulai sebelum rilis" {...MINUTES} value={v.newsMinutesBefore} onChange={(n) => set({ ...v, newsMinutesBefore: n })} disabled={off} />
          <Stepper label="Selesai setelah rilis" {...MINUTES} value={v.newsMinutesAfter} onChange={(n) => set({ ...v, newsMinutesAfter: n })} disabled={off} />
        </>
      ) : null}
      <p className="caption nx-muted">
        Yang dihitung: CPI, PPI, NFP, JOLTS, GDP, PCE, dan FOMC, dari kalender resmi BLS, BEA, dan The Fed. Berita mendadak dan berita negara lain tidak
        termasuk. Bila kalendernya tidak bisa dibaca server, bot tidak menjeda.
      </p>
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button
        block
        loading={busy && changed}
        disabled={off || !changed}
        onClick={() => void act.saveBotConfig(bot, { filters: v }, `Jeda berita ${name} tersimpan.`, panel)}
      >
        Simpan jeda berita
      </Button>
    </div>
  );
}
