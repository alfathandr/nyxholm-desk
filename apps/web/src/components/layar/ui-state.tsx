"use client";

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, type ReactNode, useState } from "react";
import type { BotId, ConfirmSheetProps, Symbol4 } from "@/components/ui/types";
import type { BotKey } from "@/lib/desk/account";
import { BOT_ORDER, symbolOf } from "@/lib/desk/base";
import { tradingApi } from "@/lib/api/trading";
import type { PythonBotId } from "@/lib/api/types/bots";
import { useActiveSymbol } from "@/lib/desk/data";
import { keys } from "@/lib/desk/keys";
import { useScreen, type Screen } from "@/lib/desk/layout";

/** `back`: dialog yang dibuka lagi setelah dialog ini selesai. */
export interface Confirm extends Pick<
  ConfirmSheetProps,
  "title" | "body" | "facts" | "acknowledge" | "confirmLabel" | "cancelLabel" | "danger"
> {
  kind: "confirm";
  run: () => Promise<unknown>;
  back?: Panel | null;
}
export type Panel =
  | { kind: "bot"; bot: BotKey }
  | { kind: "audit"; bot: BotKey }
  | { kind: "risk"; bot: BotKey }
  | { kind: "schedule"; bot: BotKey }
  | { kind: "news"; bot: PythonBotId }
  | { kind: "replay"; bot: PythonBotId }
  | { kind: "limits" }
  /** Tanpa `bot`: bot baru. Dengan `bot`: aturan bot itu diganti. */
  | { kind: "import"; bot?: PythonBotId }
  | { kind: "rules"; bot: PythonBotId }
  | { kind: "notif" }
  | { kind: "close"; id: string }
  | { kind: "levels"; id: string }
  | { kind: "order"; id: string }
  | { kind: "conditions"; sym: Symbol4 }
  | { kind: "stop" }
  | { kind: "install" }
  | { kind: "share"; of: "portfolio" }
  | { kind: "share"; of: "position" | "trade"; id: string }
  | Confirm;
interface UiState {
  screen: Screen;
  /** Instrumen yang sedang dibuka; otomatis dijadikan instrumen aktif di server. */
  sym: Symbol4;
  active: Symbol4 | null;
  setSym: (s: Symbol4) => void;
  panel: Panel | null;
  open: (p: Panel) => void;
  close: () => void;
  /** Tutup dialog ini saja. Bila pengguna sudah membuka dialog lain, dialog itu tidak disentuh. */
  leave: (p: Panel) => void;
  toast: string;
  /** `long` untuk penolakan dan peringatan, supaya sempat dibaca. */
  say: (text: string, long?: boolean) => void;
  /** Dialog yang terbuka membuat isi di belakangnya tidak bisa disentuh. */
  dialogs: number;
  holdDialog: () => () => void;
  /** Terminal layar penuh menyembunyikan navigasi. */
  full: boolean;
  setFull: (v: boolean) => void;
  /** Order yang dipilih di chart. Dibagi supaya memilih baris posisi bisa membukanya. */
  focus: string | null;
  setFocus: (id: string | null) => void;
  logFilter: BotId[];
  setLogFilter: (v: BotId[]) => void;
}
const Ui = createContext<UiState | null>(null);
export function useUi(): UiState {
  const v = useContext(Ui);
  if (!v) throw new Error("useUi dipakai di luar UiProvider");
  return v;
}

export function UiProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const screen = useScreen();
  const active = useActiveSymbol();
  const [picked, setPicked] = useState<Symbol4 | null>(null);
  const [panel, setPanel] = useState<Panel | null>(null);
  const [toast, setToast] = useState("");
  const [dialogs, setDialogs] = useState(0);
  const [full, setFull] = useState(false);
  const [focus, setFocus] = useState<string | null>(null);
  const [logFilter, setLogFilter] = useState(BOT_ORDER);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const switchSeq = useRef(0);
  const activeRef = useRef<Symbol4 | null>(active);
  useEffect(() => {
    activeRef.current = active;
  }, [active]);
  useEffect(() => () => clearTimeout(timer.current), []);

  const say = useCallback((text: string, long?: boolean) => {
    clearTimeout(timer.current);
    setToast(text);
    timer.current = setTimeout(() => setToast(""), long ? 8000 : 2600);
  }, []);
  const close = useCallback(() => setPanel(null), []);
  const leave = useCallback((p: Panel) => setPanel((now) => (now === p ? (p.kind === "confirm" && p.back) || null : now)), []);
  const setSym = useCallback(
    (s: Symbol4) => {
      setPicked(s);
      setFocus(null);
      if (activeRef.current === s) return;
      const curStatus = qc.getQueryData<{ mode?: string }>(keys.status);
      if (curStatus?.mode === "none") return;
      const seq = ++switchSeq.current;
      void tradingApi
        .setInstrument(s, crypto.randomUUID())
        .then((nextStatus) => {
          if (seq !== switchSeq.current) return;
          qc.setQueryData(keys.status, nextStatus);
          const nextSym = symbolOf(nextStatus.instrument) ?? s;
          void qc.invalidateQueries({ queryKey: keys.candles(nextSym, "M1") });
          void qc.invalidateQueries({ queryKey: keys.candles(nextSym, "M5") });
          void qc.invalidateQueries({ queryKey: keys.candles(nextSym, "M15") });
          void qc.invalidateQueries({ queryKey: keys.candles(nextSym, "H1") });
          void qc.invalidateQueries({ queryKey: keys.candles(nextSym, "H4") });
          void qc.invalidateQueries({ queryKey: keys.limits });
        })
        .catch(() => {
          /* Diamkan jika belum terhubung ke akun Exness atau gagal sementara. */
        });
    },
    [qc],
  );
  const holdDialog = useCallback(() => {
    setDialogs((n) => n + 1);
    return () => setDialogs((n) => n - 1);
  }, []);
  const sym = picked ?? active ?? "XAUUSD";
  const value = useMemo(
    () => ({
      screen,
      sym,
      active,
      setSym,
      panel,
      open: setPanel,
      close,
      leave,
      toast,
      say,
      dialogs,
      holdDialog,
      full,
      setFull,
      focus,
      setFocus,
      logFilter,
      setLogFilter,
    }),
    [screen, sym, active, setSym, panel, close, leave, toast, say, dialogs, holdDialog, full, focus, logFilter],
  );
  return <Ui value={value}>{children}</Ui>;
}
