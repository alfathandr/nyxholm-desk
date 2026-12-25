"use client";

import { useRouter } from "next/navigation";
import { useEffect, type ReactNode } from "react";
import { Button, Wordmark } from "@/components/ui";
import { renew, useSession, type SessionPhase } from "@/lib/session";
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
      {isProblem(phase) ? <SessionProblem phase={phase} /> : null}
    </main>
  );
}

const TEXT = {
  unreachable: "Server Nyxholm tidak menjawab.",
  "access-expired": "Sesi Cloudflare Access habis. Muat ulang untuk masuk lagi.",
  "no-access":
    "Email Anda belum diverifikasi Cloudflare Access. Tambahkan alamat ini ke aplikasi Access milik Nyxholm, lalu muat ulang.",
};
type Problem = keyof typeof TEXT;
export const isProblem = (phase: SessionPhase): phase is Problem => phase in TEXT;

export function SessionProblem({ phase }: { phase: Problem }) {
  const access = phase !== "unreachable";
  return (
    <>
      <p role="alert" className={`body ${styles["text"]}`}>
        {TEXT[phase]}
      </p>
      <Button variant="neutral" onClick={() => (access ? location.reload() : void renew())}>
        {access ? "Muat ulang" : "Coba lagi"}
      </Button>
    </>
  );
}
