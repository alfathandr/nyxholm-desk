"use client";

import { useMemo } from "react";
import { AiDrawer, AiFeed, AiHud, AiPlanCard, DecisionLogItem } from "@/components/ui";
import type { AiFeedProps } from "@/components/ui/types";
import {
  aiEnabled,
  aiSummary,
  auditDecisions,
  byBots,
  liveState,
  logDecision,
  newest,
  planView,
  type Decision,
} from "@/lib/desk/ai";
import { digitsOf } from "@/lib/desk/base";
import { useActiveSymbol, useAudit, useAutopilot, useDesk } from "@/lib/desk/data";
import { useBusy } from "@/lib/desk/act";
import { useLock, useNow } from "@/lib/desk/views";
import { slots, useActions } from "./actions";
import { COMMANDS, useChat } from "./chat";
import { Empty, Load } from "./parts";
import { useUi } from "./ui-state";

/** Keputusan AI dan bot Python, terbaru dulu. */
export function useDecisions(): Decision[] {
  const ai = useAutopilot().data;
  const audit = useAudit().data?.items;
  return useMemo(
    () => [...(ai ? newest(ai).map(logDecision) : []), ...auditDecisions(audit ?? [])].sort((a, b) => b.at - a.at),
    [ai, audit],
  );
}
function useLive() {
  const ai = useAutopilot();
  const active = useActiveSymbol();
  const now = useNow();
  return { ai, live: ai.data && active ? liveState(ai.data, active, now) : null };
}

/** Saklar AI, scan, dan chat. Chat berfungsi sama di akun Exness demo dan real, sesuai aturan backend. */
function useAiActs() {
  const act = useActions();
  const lock = useLock();
  const busy = useBusy();
  return {
    lock,
    switching: busy.has(slots.bot("ai_autopilot")),
    onToggle: act.toggleAi,
    onScan: act.scan,
  };
}
/** Memperbarui dirinya tiap detik, jadi dipisah supaya chart tidak ikut digambar ulang. */
export function Feed({
  drawer,
  ...rest
}: Pick<AiFeedProps, "order" | "header" | "defaultFilter" | "prompts"> & { drawer?: boolean }) {
  const { ai, live } = useLive();
  const { lock, switching, ...acts } = useAiActs();
  const chat = useChat();
  const list = useDecisions();
  const items = useMemo(() => [...list, ...chat.messages].sort((a, b) => a.at - b.at), [list, chat.messages]);
  if (ai.data === null) return null;
  if (!ai.data || !live)
    return drawer ? null : (
      <Load name="AI Autopilot" as="feed" of={ai}>
        {null}
      </Load>
    );
  const feed = (
    <AiFeed
      items={items}
      live={live}
      enabled={aiEnabled(ai.data)}
      {...acts}
      onSend={chat.send}
      onStop={chat.stop}
      busy={chat.busy}
      commands={COMMANDS}
      locked={!!lock}
      switching={switching}
      allowImages
      {...(lock ? { placeholder: lock } : {})}
      {...rest}
    />
  );
  if (!drawer) return feed;
  const summary =
    live.state === "analyzing" ? live.task || "Sedang menganalisa" : (aiSummary(ai.data) ?? "Belum ada keputusan hari ini.");
  return (
    <AiDrawer live={live} summary={summary}>
      {feed}
    </AiDrawer>
  );
}

export function Hud() {
  const { ai, live } = useLive();
  const { lock, switching, ...acts } = useAiActs();
  return (
    <Load name="AI Autopilot" space={188} of={ai}>
      {ai.data && live ? (
        <AiHud
          state={live.state}
          {...(live.countdown ? { countdown: live.countdown } : {})}
          cycle={ai.data.cyclesCount}
          summary={live.task || aiSummary(ai.data) || (live.state === "scheduled" ? live.note : "Belum ada keputusan hari ini.")}
          enabled={aiEnabled(ai.data)}
          locked={!!lock || switching}
          {...acts}
        />
      ) : null}
    </Load>
  );
}

export function useLogs(): Decision[] {
  const { logFilter } = useUi();
  const list = useDecisions();
  return useMemo(() => byBots(list, logFilter), [list, logFilter]);
}
const LOGS = 40;
export function Logs() {
  const list = useLogs();
  const [ai, audit] = [useAutopilot(), useAudit()];
  return (
    <Load name="Decision Log" as="rows" of={[ai, audit]}>
      {list.slice(0, LOGS).map((l, i) => (
        <DecisionLogItem key={l.id} {...l} actions={l.actions ?? []} defaultOpen={i < 2} />
      ))}
      {list.length ? null : <Empty>Belum ada keputusan dari bot yang dipilih hari ini.</Empty>}
    </Load>
  );
}

export function usePlan() {
  const ai = useAutopilot().data;
  const active = useActiveSymbol();
  const desk = useDesk();
  return useMemo(() => (ai && active ? planView(ai, digitsOf(desk, active)) : null), [ai, active, desk]);
}
/** Rencana dan analisa AI selalu tentang instrumen aktif, jadi tidak ditampilkan untuk instrumen lain. */
export function Plan({ of }: { of?: string }) {
  const ai = useAutopilot();
  const active = useActiveSymbol();
  const plan = usePlan();
  return (
    <Load name="Rencana AI" space={246} of={ai}>
      {of && active && of !== active ? (
        <Empty>
          AI menganalisa {active}. Belum ada rencana untuk {of}.
        </Empty>
      ) : plan ? (
        <AiPlanCard {...plan} />
      ) : (
        <Empty>Belum ada rencana dari analisa terakhir.</Empty>
      )}
    </Load>
  );
}
