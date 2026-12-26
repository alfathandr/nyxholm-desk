"use client";

import Link from "next/link";
import { AddAccount } from "@/components/akun/exness";
import { Button } from "@/components/ui";
import { useBusy } from "@/lib/desk/act";
import { useAccounts } from "@/lib/desk/data";
import { useOffline, useProfiles } from "@/lib/desk/views";
import { useAdmin } from "@/lib/session";
import { slots, useActions } from "./actions";
import { Load } from "./parts";

/** Tampil selama belum ada akun Exness yang terhubung. Isinya akun yang sudah tersimpan, atau formulir bila belum ada. */
export function Connect() {
  const accounts = useAccounts();
  const profiles = useProfiles();
  const act = useActions();
  const offline = useOffline();
  const busy = useBusy().has(slots.account);
  const admin = useAdmin();
  const list = (profiles?.list ?? []).filter((p) => p.id !== profiles?.value);
  if (accounts.data && !list.length) return <AddAccount first />;
  return (
    <section className="nx-card" aria-label="Hubungkan akun Exness">
      <h2 className="heading">Hubungkan akun Exness</h2>
      <p className="body nx-muted">
        Chart dan Rekomendasi Entry tetap berjalan. {admin ? "Order, chat AI, dan bot" : "Order dan bot"} baru bisa dipakai setelah akun terhubung.
      </p>
      <Load name="Akun" as="lines" of={accounts}>
        {list.map((p) => (
          <Button key={p.id} block size="l" loading={busy} disabled={!!offline} onClick={() => act.pickProfile(p)}>
            Hubungkan {p.name}
          </Button>
        ))}
      </Load>
      {list.length ? (
        <Link className="nx-btn nx-btn-neutral nx-btn-l nx-block" href="/akun">
          <span>Kelola akun Exness</span>
        </Link>
      ) : null}
    </section>
  );
}
