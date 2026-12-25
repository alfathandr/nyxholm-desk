"use client";

import { ModeTag } from "@/components/ui";
import { cash } from "@/lib/desk/base";
import { useAccount, useDesk } from "@/lib/desk/data";
import { useMode } from "@/lib/desk/views";
import { MonitorFrame, type UsePane } from "./monitor-frame";
import { useTerminal } from "./terminal";
import { useUi } from "./ui-state";

const usePane: UsePane = (sym, tf) => {
  const { i, view } = useTerminal(sym, tf);
  return { price: i.price, change: i.day.change, tone: i.day.tone, view: (height) => view(height, true) };
};

export function Monitor({ onClose }: { onClose: () => void }) {
  const { setSym } = useUi();
  const desk = useDesk();
  const mode = useMode();
  const account = useAccount().data;
  return (
    <MonitorFrame
      usePane={usePane}
      onOpen={setSym}
      onClose={onClose}
      end={
        <>
          {mode ? <ModeTag mode={mode} /> : null}
          <span className="label nx-num nx-muted">Floating {cash(desk, account?.floatingPnl)}</span>
        </>
      }
    />
  );
}
