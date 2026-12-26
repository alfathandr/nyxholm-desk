"use client";

import { useRouter } from "next/navigation";
import { useState, useSyncExternalStore, type ReactNode } from "react";
import { IconButton } from "@/components/ui";
import { loginMessage } from "@/components/masuk/login-message";
import { useScreen } from "@/lib/desk/layout";
import { useSession } from "@/lib/session";

/** Halaman di dalam kerangka aplikasi. Tanpa engine tidak ada bilah navigasi, jadi judulnya dibawa sendiri. */
export function Screen({ title, back = "/", children }: { title: string; back?: string; children: ReactNode }) {
  const { user } = useSession();
  const { layout } = useScreen();
  const bar = layout !== "mobile" && user?.tradingReady;
  const router = useRouter();
  const leave = <IconButton variant="ghost" icon="left" label="Kembali" onClick={() => router.push(back)} />;
  if (bar)
    return (
      <div className="nx-scroll ly-col ly-narrow">
        {back === "/" ? null : (
          <div className="nx-row">
            {leave}
            <h2 className="heading ly-break">{title}</h2>
          </div>
        )}
        {children}
      </div>
    );
  return (
    <main className="ly-page ly-narrow">
      <div className="nx-row">
        {leave}
        <h1 className="title">{title}</h1>
      </div>
      {children}
    </main>
  );
}

const watch = (l: () => void) => {
  window.addEventListener("online", l);
  window.addEventListener("offline", l);
  return () => {
    window.removeEventListener("online", l);
    window.removeEventListener("offline", l);
  };
};
const useOnline = () =>
  useSyncExternalStore(
    watch,
    () => navigator.onLine,
    () => true,
  );

/** Satu aksi pada satu waktu, dengan hasil yang tertulis di tempatnya. Tidak pernah diulang otomatis. */
export function useTask(reason: (e: unknown) => string | null = () => null) {
  const online = useOnline();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const run = async (task: () => Promise<unknown>, done: string): Promise<boolean> => {
    setBusy(true);
    setResult(null);
    try {
      await task();
      setResult({ ok: true, text: done });
      return true;
    } catch (e) {
      setResult({ ok: false, text: reason(e) ?? loginMessage(e) });
      return false;
    } finally {
      setBusy(false);
    }
  };
  const note = !online ? (
    <p className="caption nx-muted">Anda sedang offline. Perubahan dikunci.</p>
  ) : result ? (
    <p role={result.ok ? "status" : "alert"} className={`label ${result.ok ? "nx-up" : "nx-down"}`}>
      {result.text}
    </p>
  ) : null;
  return { run, busy, off: busy || !online, note };
}

const FORMAT = new Intl.DateTimeFormat("id-ID", {
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
  timeZone: "Asia/Jakarta",
});
export const when = (iso: string) => `${FORMAT.format(new Date(iso))} WIB`;
