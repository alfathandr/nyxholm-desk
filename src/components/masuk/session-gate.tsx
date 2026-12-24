"use client";

import { useRouter } from "next/navigation";
import { useEffect, type ReactNode } from "react";
import { Button, Wordmark } from "@/components/ui";
import { renew, useSession } from "@/lib/session";
import styles from "./masuk.module.css";

/** Isi hanya dirender setelah sesi pemilik terbukti hidup. */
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
      {phase === "unreachable" || phase === "access-expired" ? <SessionProblem phase={phase} /> : null}
    </main>
  );
}

export function SessionProblem({ phase }: { phase: "unreachable" | "access-expired" }) {
  const access = phase === "access-expired";
  return (
    <>
      <p role="alert" className={`body ${styles["text"]}`}>
        {access ? "Sesi Cloudflare Access habis. Muat ulang untuk masuk lagi." : "Server Nyxholm tidak menjawab."}
      </p>
      <Button variant="neutral" onClick={() => (access ? location.reload() : void renew())}>
        {access ? "Muat ulang" : "Coba lagi"}
      </Button>
    </>
  );
}
