"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { ChartBotFilter, Segmented } from "@/components/ui";
import type { BotId } from "@/components/ui/types";
import { SYMBOLS } from "@/lib/desk/base";
import { useAdmin } from "@/lib/session";
import { Feed, Hud, Logs, Plan } from "./ai-parts";
import { Head, Pill } from "./parts";
import { MobileTitle } from "./shell";
import { useUi } from "./ui-state";

export const SYMBOL_OPTIONS = SYMBOLS.map((s) => ({ value: s, label: s.slice(0, 3) }));
const PROMPTS = ["Analisa XAUUSD", "Ringkas hari ini"];
const TABS = [
  { value: "live", label: "Live" },
  { value: "log", label: "Decision Log" },
  { value: "plan", label: "Rencana" },
] as const;

const NONE: BotId[] = [];
function Filter({ compact }: { compact?: boolean }) {
  const { logFilter, setLogFilter } = useUi();
  return <ChartBotFilter hide={NONE} compact={!!compact} value={logFilter} onChange={setLogFilter} />;
}

/** Fitur berbiaya AI hanya untuk admin. Server juga menolaknya. */
export function Ai() {
  const admin = useAdmin();
  const router = useRouter();
  useEffect(() => {
    if (!admin) router.replace("/");
  }, [admin, router]);
  return admin ? <Agent /> : null;
}

function Agent() {
  const { screen, sym, setSym } = useUi();
  const [tab, setTab] = useState<(typeof TABS)[number]["value"]>("live");
  const pick = (
    <Segmented variant="quiet" size="s" label="Instrumen analisa" options={SYMBOL_OPTIONS} value={sym} onChange={setSym} />
  );
  if (screen.layout === "mobile")
    return (
      <main className="ly-ai">
        <div style={{ padding: "0 12px 8px" }}>
          <MobileTitle title="AI" side="Agent trading" />
          <Segmented label="Isi layar AI" options={[...TABS]} value={tab} onChange={setTab} />
        </div>
        {tab === "live" ? (
          <div className="ly-fill ly-ai-feed">
            <Feed order="newest-first" prompts={PROMPTS} />
          </div>
        ) : (
          <div className="ly-page ly-ai-tab">
            {tab === "log" ? (
              <>
                <Filter />
                <div style={{ paddingTop: 4 }}>
                  <Logs />
                </div>
              </>
            ) : (
              <>
                <Hud />
                <Plan />
                <Pill>Lihat di chart</Pill>
              </>
            )}
          </div>
        )}
      </main>
    );
  if (screen.layout === "tablet")
    return (
      <div className="t-ai">
        <div style={{ minHeight: 0 }}>
          <Feed defaultFilter="message" prompts={PROMPTS} />
        </div>
        <div className="ly-col" style={{ minHeight: 0 }}>
          {pick}
          <Plan of={sym} />
          <div className="ly-head" style={{ minHeight: 0, paddingRight: 0 }}>
            <h2 className="heading">Decision Log</h2>
            <Filter compact />
          </div>
          <div className="nx-scroll ly-fill">
            <Logs />
          </div>
        </div>
      </div>
    );
  return (
    <div className="d-ai">
      <div className="nx-scroll ly-col">
        {pick}
        <Hud />
        <Plan of={sym} />
        <Pill>Lihat di chart</Pill>
      </div>
      <div style={{ minHeight: 0 }}>
        <Feed defaultFilter="message" header={false} prompts={PROMPTS} />
      </div>
      <section aria-label="Decision Log" className="ly-col" style={{ minHeight: 0 }}>
        <Head tall title="Decision Log" end={<Filter compact />} />
        <div className="nx-scroll ly-fill">
          <Logs />
        </div>
      </section>
    </div>
  );
}
