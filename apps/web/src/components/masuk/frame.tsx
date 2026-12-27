"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState, useSyncExternalStore, type ReactNode } from "react";
import { BASE_PATH } from "@/lib/config";
import { useSession } from "@/lib/session";
import { loginMessage, REFUSED } from "./login-message";
import { MarketHero } from "./market-hero";
import { SessionProblem } from "./session-gate";
import styles from "./masuk.module.css";

/** Kerangka halaman masuk, daftar, dan lupa password. Pengguna yang sudah masuk diantar ke beranda. */
export function Gate({ title, children, foot }: { title: string; children: ReactNode; foot: ReactNode }) {
  const { phase } = useSession();
  const router = useRouter();
  useEffect(() => {
    if (phase === "authenticated") router.replace("/");
  }, [phase, router]);
  return (
    <div className={styles["page"]}>
      <MarketHero />
      <div className={styles["side"]}>
        <main className={styles["form"]}>
          <h1 className="title">{title}</h1>
          {phase === "unreachable" ? <SessionProblem /> : children}
          {foot}
        </main>
      </div>
    </div>
  );
}

/** Satu permintaan pada satu waktu. `wait` juga menyala selama status sesi belum diketahui. */
export function useSend() {
  const { phase, refused } = useSession();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const wait = busy || phase !== "anonymous";
  const send = async (task: () => Promise<unknown>): Promise<boolean> => {
    if (wait) return false;
    setBusy(true);
    setError(null);
    try {
      await task();
      return true;
    } catch (e) {
      setError(loginMessage(e));
      return false;
    } finally {
      setBusy(false);
    }
  };
  const problem = error ?? (refused && !wait ? REFUSED : null);
  const alert = problem ? (
    <p role="alert" className="label nx-down">
      {problem}
    </p>
  ) : null;
  return { send, wait, busy, alert };
}

const still = () => () => {};
/** Isi form yang baru bisa diisi setelah skrip siap. Teks yang diketik sebelum itu akan terhapus. */
export function Fields({ children }: { children: ReactNode }) {
  const live = useSyncExternalStore(
    still,
    () => true,
    () => false,
  );
  return (
    <fieldset className={styles["group"]} disabled={!live}>
      {children}
    </fieldset>
  );
}

/** Tautan biasa, supaya halaman masuk tetap bisa dibuka tanpa memuat kode aplikasi. */
export const Go = ({ to, children }: { to: string; children: ReactNode }) => (
  <a className={`label ${styles["link"]}`} href={`${BASE_PATH}${to}`}>
    {children}
  </a>
);
export const Links = ({ children }: { children: ReactNode }) => <nav className={styles["links"]}>{children}</nav>;
