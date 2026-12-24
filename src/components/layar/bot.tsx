"use client";

import { useState } from "react";
import { BotCard, RiskGuard } from "@/components/ui";
import { BOTS } from "@/components/ui/base";
import type { BotKey } from "@/lib/desk/account";
import { useAutopilot, useBots, useLimits, useStatus } from "@/lib/desk/data";
import { activeText, useBotViews, useLock, useRisk } from "@/lib/desk/views";
import { Positions } from "./cards";
import { AuditRows, Settings } from "./panels";
import { Empty, Head, Load } from "./parts";
import { MobileTitle } from "./shell";
import { useUi } from "./ui-state";

/** `picked` memberi garis pada kartu yang pengaturannya sedang tampil di samping. */
function Cards({ picked, onPick, audit }: { picked?: BotKey | undefined; onPick: (b: BotKey) => void; audit?: boolean }) {
  const { open } = useUi();
  const views = useBotViews();
  return views.map(({ settings: _s, today: _t, month: _m, monthSince: _d, note: _n, ...b }) => (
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
        locked
        onSettings={() => onPick(b.bot)}
        {...(b.bot === "ai_autopilot" ? {} : { onPause: noop })}
        {...(audit ? { onAudit: () => open({ kind: "audit", bot: b.bot }) } : {})}
      />
    </div>
  ));
}
const noop = () => undefined;

function Guard() {
  const items = useRisk();
  const lock = useLock();
  const killed = !!useStatus().data?.haltActive;
  return (
    <Load name="Batas risiko" of={[useLimits(), useAutopilot()]}>
      <RiskGuard items={items} killActive={killed} locked note={lock} />
    </Load>
  );
}

const Audit = ({ bot }: { bot: BotKey }) => (
  <section className="nx-card" style={{ gap: 4 }}>
    <h3 className="heading">Log audit {BOTS[bot].name}</h3>
    <AuditRows bot={bot} />
  </section>
);

export function Bot() {
  const { screen, open } = useUi();
  const [picked, setPicked] = useState<BotKey>("mm_hunter");
  const views = useBotViews();
  const killed = !!useStatus().data?.haltActive;
  const of = [useBots(), useAutopilot()];
  if (screen.layout === "mobile")
    return (
      <main className="ly-page">
        <MobileTitle title="Bot" side={activeText(views, killed)} />
        <Load name="Bot" of={of}>
          <Cards onPick={(bot) => open({ kind: "bot", bot })} audit />
        </Load>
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
      <Load name="Bot" of={of}>
        <div className="ly-two">
          <Cards picked={beside ? picked : undefined} onPick={pick} />
        </div>
      </Load>
      <Head title="Posisi yang dipegang bot" more="Buka chart" href="/terminal" />
      <Positions two bots empty={<Empty>Tidak ada posisi yang dipegang bot.</Empty>} />
    </>
  );
  if (!tablet)
    return (
      <div className="d-bot">
        <div className="nx-scroll ly-col">{list}</div>
        <div className="nx-scroll">
          <Settings bot={picked} />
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
          <Settings bot={picked} />
        </div>
      ) : null}
    </div>
  );
}
