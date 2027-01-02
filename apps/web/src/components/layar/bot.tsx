"use client";

import { botOf } from "@/components/ui/bot-id";
import { useState } from "react";
import { BotCard, RiskGuard } from "@/components/ui";
import type { BotKey } from "@/lib/desk/account";
import { useBusy } from "@/lib/desk/act";
import { useAutopilot, useBots, useLimits, useStatus } from "@/lib/desk/data";
import { activeText, useBotViews, useLock, useNoAccount, useOffline, useRisk } from "@/lib/desk/views";
import { slots, useActions } from "./actions";
import { Connect } from "./akun";
import { Positions } from "./cards";
import { CustomCard } from "./custom-bots";
import { AuditRows, Settings } from "./panels";
import { Empty, Head, Load } from "./parts";
import { MobileTitle } from "./shell";
import { useUi } from "./ui-state";

/** `picked` memberi garis pada kartu yang pengaturannya sedang tampil di samping. */
function Cards({ picked, onPick, audit }: { picked?: BotKey | undefined; onPick: (b: BotKey) => void; audit?: boolean }) {
  const { open } = useUi();
  const act = useActions();
  const lock = useLock();
  const busy = useBusy();
  const views = useBotViews();
  if (!views.length) return <Empty>Belum ada bot yang diizinkan untuk akun Anda.</Empty>;
  return views.map((view) => {
    const { settings: _s, today: _t, month: _m, monthSince: _d, note: _n, schedule: _h, ...b } = view;
    return (
      <div
        key={b.bot}
        style={{
          borderRadius: "var(--radius-xl)",
          outline: picked === b.bot ? "1.5px solid var(--accent)" : "none",
          outlineOffset: -1.5,
          display: "grid",
        }}
      >
        <BotCard
          {...b}
          locked={!!lock || busy.has(slots.bot(b.bot))}
          onToggle={(on) => act.toggleBot(view, on)}
          onSettings={() => onPick(b.bot)}
          {...(b.bot === "ai_autopilot" ? {} : { onPause: () => act.pauseBot(view) })}
          {...(audit ? { onAudit: () => open({ kind: "audit", bot: b.bot }) } : {})}
        />
      </div>
    );
  });
}

function Guard() {
  const items = useRisk();
  const lock = useOffline();
  const act = useActions();
  const { open } = useUi();
  const busy = useBusy().has(slots.halt);
  const killed = !!useStatus().data?.haltActive;
  return (
    <Load name="Batas risiko" space={256} of={[useLimits(), useAutopilot()]}>
      <RiskGuard items={items} killActive={killed} locked={!!lock || busy} {...(lock ? { note: lock } : {})} onKill={act.halt} onEdit={() => open({ kind: "limits" })} />
    </Load>
  );
}

const Audit = ({ bot }: { bot: BotKey }) => (
  <section className="nx-card" style={{ gap: 4 }}>
    <h3 className="heading">Log audit {botOf(bot).name}</h3>
    <AuditRows bot={bot} />
  </section>
);

const ReportLink = () => <Head title="Rapor sinyal chart" more="Lihat hasilnya" href="/rapor" />;

export function Bot() {
  const { screen, open } = useUi();
  const [chosen, setPicked] = useState<BotKey>("mm_hunter");
  const views = useBotViews();
  /* Bot yang dipilih bisa saja tidak diizinkan untuk pengguna ini, atau sudah dihapus. */
  const picked = views.length && !views.some((v) => v.bot === chosen) ? views[0]!.bot : chosen;
  const killed = !!useStatus().data?.haltActive;
  const none = useNoAccount();
  const of = [useBots(), useAutopilot()];
  if (screen.layout === "mobile")
    return (
      <main className="ly-page">
        <MobileTitle title="Bot" side={activeText(views, killed)} />
        {none ? <Connect /> : null}
        <Load name="Bot" as="cards" space={956} of={of}>
          <Cards onPick={(bot) => open({ kind: "bot", bot })} audit />
        </Load>
        <CustomCard />
        <ReportLink />
        <Guard />
      </main>
    );
  const tablet = screen.layout === "tablet";
  /* Tablet potret tidak punya kolom pengaturan, jadi dibuka sebagai dialog. */
  const beside = !tablet || screen.land;
  const pick = (bot: BotKey) => {
    setPicked(bot);
    if (!beside) open({ kind: "bot", bot });
  };
  const list = (
    <>
      {none ? <Connect /> : null}
      <Load name="Bot" as="cards" space={480} of={of}>
        <div className="ly-two">
          <Cards picked={beside ? picked : undefined} onPick={pick} />
        </div>
      </Load>
      <CustomCard />
      <ReportLink />
      <Head title="Posisi yang dipegang bot" more="Buka chart" href="/terminal" />
      <Positions two bots empty={<Empty>Tidak ada posisi yang dipegang bot.</Empty>} />
    </>
  );
  if (!tablet)
    return (
      <div className="d-bot">
        <div className="nx-scroll ly-col">{list}</div>
        <div className="nx-scroll">
          <Settings key={picked} bot={picked} />
        </div>
        <div className="nx-scroll ly-col">
          <Guard />
          <Audit bot={picked} />
        </div>
      </div>
    );
  return (
    <div className="t-bot t-one">
      <div className="nx-scroll ly-col">
        {list}
        <div className="ly-two" style={{ alignItems: "start" }}>
          <Guard />
          <Audit bot={picked} />
        </div>
      </div>
      {beside ? (
        <div className="nx-scroll">
          <Settings key={picked} bot={picked} />
        </div>
      ) : null}
    </div>
  );
}
