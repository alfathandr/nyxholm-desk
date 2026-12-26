"use client";

import { useRouter } from "next/navigation";
import { useEffect, type ReactNode } from "react";
import { Button, Wordmark } from "@/components/ui";
import { renew, useSession } from "@/lib/session";
import styles from "./masuk.module.css";

/** Isi hanya dirender setelah sesi terbukti hidup. */
export function SessionGate({ children }: { children: ReactNode }) {
  const { phase } = useSession();
  const router = useRouter();
  useEffect(() => {
    if (phase === "anonymous") router.replace("/login");
  }, [phase, router]);

  if (phase === "authenticated") return children;
  return (
    <main className={styles["center"]} aria-busy={phase === "loading"}>
      <Wordmark width={120} />
      {phase === "unreachable" ? <SessionProblem /> : null}
    </main>
  );
}

export function SessionProblem() {
  return (
    <>
      <p role="alert" className={`body ${styles["text"]}`}>
        Server Nyxholm tidak menjawab.
      </p>
      <Button variant="neutral" onClick={() => void renew()}>
        Coba lagi
      </Button>
    </>
  );
}
