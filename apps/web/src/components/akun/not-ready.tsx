"use client";

import { QueryClientProvider } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ReactNode } from "react";
import { Button, Icon, Wordmark } from "@/components/ui";
import { BASE_PATH } from "@/lib/config";
import { makeClient } from "@/lib/desk/data";
import { logout } from "@/lib/session";
import { ExnessAccounts } from "./exness";
import { useTask } from "./frame";

/** Untuk pengguna yang belum punya akun Exness, jadi juga belum punya engine. Dari trading hanya daftar akun yang dipanggil. */
export function NotReady({ children }: { children: ReactNode }) {
  const [client] = useState(makeClient);
  const at = usePathname();
  return (
    <QueryClientProvider client={client}>
      <div id="layar" className="ly is-mob">
        <div className="ly-body">{at === "/akun" ? children : <Waiting />}</div>
      </div>
    </QueryClientProvider>
  );
}

function Waiting() {
  const { run, busy, note } = useTask();
  return (
    <main className="ly-page ly-narrow">
      <div style={{ padding: "8px 4px" }}>
        <Wordmark width={120} />
      </div>
      <section className="nx-card" aria-label="Belum ada akun Exness">
        <h1 className="title">Belum ada akun Exness</h1>
        <p className="body nx-muted">
          Order, posisi, dan bot tampil setelah akun Anda terhubung. Chart dan Rekomendasi Entry sudah bisa dilihat sekarang.
        </p>
        <a className="nx-btn nx-btn-neutral nx-btn-l nx-block" href={`${BASE_PATH}/tamu`}>
          <Icon name="terminal" size={20} />
          <span>Lihat chart</span>
        </a>
        <Link className="nx-btn nx-btn-neutral nx-btn-l nx-block" href="/akun">
          <Icon name="user" size={20} />
          <span>Akun dan perangkat</span>
        </Link>
        <Button variant="ghost" icon="power" block loading={busy} onClick={() => void run(logout, "")}>
          Keluar
        </Button>
        {note}
      </section>
      <ExnessAccounts />
    </main>
  );
}
