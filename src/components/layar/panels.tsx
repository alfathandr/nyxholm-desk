"use client";

import { BotSettings, IconButton, InstrumentMark } from "@/components/ui";
import { BOTS } from "@/components/ui/base";
import { clock } from "@/lib/format";
import { notices, type BotKey } from "@/lib/desk/account";
import { auditText, logDecision, newest } from "@/lib/desk/ai";
import { useAudit, useAutopilot, useBots, useEvents } from "@/lib/desk/data";
import { useBotViews, useLock } from "@/lib/desk/views";
import { Dialog, Load } from "./parts";
import { useUi } from "./ui-state";

export function Settings({ bot, onClose }: { bot: BotKey; onClose?: () => void }) {
  const views = useBotViews();
  const lock = useLock();
  const { open } = useUi();
  const [bots, ai] = [useBots(), useAutopilot()];
  const v = views.find((b) => b.bot === bot);
  return (
    <Load name="Pengaturan bot" of={bot === "ai_autopilot" ? ai : bots}>
      {v ? (
        <BotSettings
          bot={v.bot}
          value={v.settings}
          status={v.status}
          open={v.open}
          today={v.today}
          {...(v.month ? { month: v.month } : {})}
          {...(v.monthSince ? { monthSince: v.monthSince } : {})}
          {...(v.warning ? { warning: v.warning } : {})}
          locked={lock}
          {...(onClose ? { onClose, onAudit: () => open({ kind: "audit", bot }) } : {})}
        />
      ) : null}
    </Load>
  );
}

const MAX = 12;
/** Log audit bot Python berasal dari audit engine. AI Autopilot memakai siklus analisanya. */
export function AuditRows({ bot }: { bot: BotKey }) {
  const isAi = bot === "ai_autopilot";
  const audit = useAudit(bot, !isAi);
  const ai = useAutopilot();
  const rows = isAi
    ? ai.data
      ? newest(ai.data).map((l) => {
          const d = logDecision(l);
          return { id: l.id, at: l.createdAt, text: d.actions?.join(" ") || d.lines.at(-1)?.text || "Siklus tanpa catatan." };
        })
      : []
    : (audit.data?.items ?? []).map((a) => ({ id: a.id, at: a.createdAt, text: auditText(a) }));
  return (
    <Load name="Log audit" of={isAi ? ai : audit}>
      {rows.slice(0, MAX).map((r) => (
        <div key={r.id} className="ly-row ly-audit">
          <span className="num-sm nx-num nx-muted">{clock(r.at)}</span>
          <span className="body">{r.text}</span>
        </div>
      ))}
      {rows.length ? null : <p className="caption nx-muted">Belum ada catatan.</p>}
    </Load>
  );
}

function Notices() {
  const events = useEvents(true);
  const { close } = useUi();
  const list = notices(events.data?.events ?? []);
  return (
    <section className="nx-card" style={{ gap: 4 }}>
      <header className="nx-row">
        <h2 className="heading nx-grow">Notifikasi</h2>
        <IconButton variant="ghost" icon="close" label="Tutup panel" onClick={close} />
      </header>
      <Load name="Notifikasi" of={events}>
        {list.map((n) => (
          <div key={n.id} className="ly-row" style={{ display: "grid", gap: 2 }}>
            <div className="nx-row">
              <span className="nx-row nx-grow">
                {n.symbol ? (
                  <>
                    <InstrumentMark symbol={n.symbol} size={20} />
                    <span className="num-sm">{n.symbol}</span>
                  </>
                ) : null}
              </span>
              <span className="caption nx-muted nx-num">{n.time}</span>
            </div>
            <span className="body">{n.text}</span>
          </div>
        ))}
        {list.length ? null : <p className="caption nx-muted">Belum ada notifikasi.</p>}
      </Load>
    </section>
  );
}

export function Panels() {
  const { panel, close, screen } = useUi();
  if (!panel) return null;
  if (panel.kind === "notif")
    return (
      <Dialog label="Notifikasi" onClose={close}>
        <Notices />
      </Dialog>
    );
  if (panel.kind === "bot")
    return (
      <Dialog label={`Pengaturan ${BOTS[panel.bot].name}`} onClose={close}>
        <Settings bot={panel.bot} onClose={close} />
      </Dialog>
    );
  return (
    <Dialog label={`Log audit ${BOTS[panel.bot].name}`} onClose={close}>
      <section className="nx-card" style={{ gap: 4 }}>
        <header className="nx-row" style={screen.layout === "mobile" ? { margin: "-8px -8px 4px 0" } : undefined}>
          <h2 className="heading nx-grow">Log audit {BOTS[panel.bot].name}</h2>
          <IconButton variant="ghost" icon="close" label="Tutup log audit" onClick={close} />
        </header>
        <AuditRows bot={panel.bot} />
      </section>
    </Dialog>
  );
}
