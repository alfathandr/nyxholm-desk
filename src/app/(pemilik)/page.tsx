"use client";

import { useState } from "react";
import { SessionGate } from "@/components/masuk/session-gate";
import { Button, Wordmark } from "@/components/ui";
import { logout } from "@/lib/session";
import styles from "@/components/masuk/masuk.module.css";

/* Tempat sementara sampai Beranda dipasang di Fase 3. */
export default function Home() {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const leave = async () => {
    setBusy(true);
    setFailed(false);
    try {
      await logout();
    } catch {
      setFailed(true);
      setBusy(false);
    }
  };
  return (
    <SessionGate>
      <main className={styles["center"]}>
        <Wordmark width={120} />
        <h1 className="heading">Anda sudah masuk</h1>
        <p className="body nx-muted">Layar trading belum dipasang.</p>
        <Button variant="neutral" loading={busy} onClick={() => void leave()}>
          Keluar
        </Button>
        {failed ? (
          <p role="alert" className="label nx-down">
            Gagal keluar. Sesi masih aktif, coba lagi.
          </p>
        ) : null}
      </main>
    </SessionGate>
  );
}
