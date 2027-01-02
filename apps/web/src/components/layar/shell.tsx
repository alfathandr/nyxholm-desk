"use client";

import { QueryClientProvider } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useMemo, useState, type MouseEvent, type ReactNode } from "react";
import { Button, Icon, IconButton, InstrumentTabs, ModeTag, ProfileSwitcher, Wordmark } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { BASE_PATH } from "@/lib/config";
import { makeClient, useInstruments, useStatus } from "@/lib/desk/data";
import { feedHealth, startLink, useLink } from "@/lib/desk/link";
import { resetActs, useBusy } from "@/lib/desk/act";
import { useCondition, useMode, useNow, useOffline, useProfiles } from "@/lib/desk/views";
import { applyUpdate, install, postponeUpdate, usePwa } from "@/lib/pwa";
import { logout, useAdmin } from "@/lib/session";
import { slots, useActions } from "./actions";
import { ChatProvider } from "./chat";
import { DeskAlerts } from "./desk-alerts";
import { Panels } from "./panels";
import { UiProvider, useUi } from "./ui-state";

const NAV = [
  ["/", "Beranda", "home"],
  ["/pasar", "Pasar", "market"],
  ["/terminal", "Terminal", "terminal"],
  ["/bot", "Bot", "bot"],
  ["/jurnal", "Jurnal", "journal"],
  ["/ai", "AI", "chat"],
  ["/hermes", "Hermes", "settings"],
] as const;

export function DeskProvider({ children }: { children: ReactNode }) {
  const [client] = useState(makeClient);
  useEffect(() => {
    const stop = startLink(client);
    return () => {
      stop();
      resetActs();
    };
  }, [client]);
  return (
    <QueryClientProvider client={client}>
      <UiProvider>
        <ChatProvider>
          <Shell>{children}</Shell>
          <DeskAlerts />
        </ChatProvider>
      </UiProvider>
    </QueryClientProvider>
  );
}

function Nav({ rail }: { rail?: boolean }) {
  const at = usePathname();
  const admin = useAdmin();
  return (
    <nav className={cx("nx-nav", rail ? "nx-nav-rail" : "nx-nav-bar ly-bar")} aria-label="Navigasi utama">
      {/* Bilah bawah ponsel hanya muat lima. */}
      {NAV.filter(([href]) => {
        if (href === "/hermes") return rail && admin;
        if (href === "/ai") return admin;
        return href !== "/jurnal" || rail || !admin;
      }).map(([href, label, icon]) => {
        const on = at === href;
        return (
          <Link
            prefetch
            key={href}
            href={href}
            className={cx("nx-nav-item", on && "is-active")}
            aria-current={on ? "page" : undefined}
            aria-label={rail ? undefined : label}
          >
            <Icon name={icon} size={22} />
            {rail || on ? <span className="nx-nav-label">{label}</span> : null}
          </Link>
        );
      })}
    </nav>
  );
}

/** Selama jenis akun belum diketahui, menu tetap ada supaya pengguna bisa keluar. */
const UNKNOWN = { list: [{ id: "-", name: "Akun", detail: "Belum dimuat", connection: "unknown" as const }], value: "-" };
export function Profile({ hero }: { hero?: boolean }) {
  const p = useProfiles() ?? UNKNOWN;
  const { say, open } = useUi();
  const router = useRouter();
  const admin = useAdmin();
  const pwa = usePwa();
  const act = useActions();
  const lock = useOffline();
  const busy = useBusy().has(slots.account);
  const pick = (id: string) => {
    const to = p.list.find((x) => x.id === id);
    if (to && id !== p.value) act.pickProfile(to);
  };
  const leave = () => logout().catch(() => say("Gagal keluar. Sesi masih aktif, coba lagi."));
  return (
    <ProfileSwitcher
      profiles={p.list}
      value={p.value}
      locked={!!lock || busy}
      onChange={pick}
      onHero={!!hero}
      links={[
        { icon: "journal", label: "Jurnal trading", onClick: () => router.push("/jurnal") },
        { icon: "style", label: "Rapor sinyal", onClick: () => router.push("/rapor") },
        { icon: "user", label: "Akun dan perangkat", onClick: () => router.push("/akun") },
        ...(admin
          ? [
              { icon: "chat", label: "Hermes", onClick: () => router.push("/hermes") },
              { icon: "users", label: "Pengguna", onClick: () => router.push("/pengguna") },
              { icon: "settings", label: "Koneksi", onClick: () => router.push("/koneksi") },
              { icon: "online", label: "Kesehatan server", onClick: () => router.push("/kesehatan") },
            ]
          : []),
      ]}
      {...(pwa.install ? { onInstall: () => (pwa.install === "ios" ? open({ kind: "install" }) : void install()) } : {})}
      onLogout={() => void leave()}
    />
  );
}
export function Share({ variant = "solid" }: { variant?: "solid" | "hero" }) {
  const { open } = useUi();
  const share = () => open({ kind: "share", of: "portfolio" });
  return <IconButton icon="share" label="Bagikan portfolio" variant={variant} onClick={share} />;
}
export function Bell({ variant = "solid" }: { variant?: "solid" | "hero" }) {
  const { open } = useUi();
  return <IconButton icon="bell" label="Notifikasi" variant={variant} onClick={() => open({ kind: "notif" })} />;
}

function Kill() {
  const act = useActions();
  const lock = useOffline();
  const busy = useBusy().has(slots.halt);
  const killed = !!useStatus().data?.haltActive;
  return (
    <div className="ly-kill">
      <IconButton
        icon={killed ? "lock" : "halt"}
        label={killed ? "Buka kunci trading" : "Hentikan semua bot"}
        onClick={act.halt}
        disabled={!!lock || busy}
      />
      <span className="caption">{killed ? "Terkunci" : "Stop bot"}</span>
    </div>
  );
}

/** Keadaan yang membuat angka di layar tidak bisa dipercaya sebagai harga sekarang. */
function Alert() {
  const { alert } = useCondition();
  if (!alert) return null;
  return (
    <div role="alert" className="label ly-alert">
      <span>{alert}</span>
    </div>
  );
}

function NewVersion() {
  const { update } = usePwa();
  const { online } = useLink();
  const busy = useBusy().size > 0;
  /* Muat ulang saat offline hanya membuka halaman offline. */
  if (!update || !online) return null;
  return (
    <div role="status" className="label ly-alert is-info">
      <span>Versi baru tersedia.</span>
      <Button variant="neutral" size="s" onClick={postponeUpdate}>
        Nanti
      </Button>
      <Button size="s" disabled={busy} onClick={applyUpdate}>
        Muat ulang
      </Button>
    </div>
  );
}

const TITLES: Record<string, string> = { "/pasar": "Pasar", "/bot": "Bot", "/ai": "AI", "/jurnal": "Jurnal", "/rapor": "Rapor sinyal", "/akun": "Akun", "/pengguna": "Pengguna", "/koneksi": "Koneksi", "/kesehatan": "Kesehatan server" };
function TopbarInstruments({ at }: { at: string }) {
  const router = useRouter();
  const items = useInstruments();
  const { sym, setSym } = useUi();
  const tabs = useMemo(
    () => items.map((i) => ({ symbol: i.symbol, price: i.price, change: i.day.change, tone: i.day.tone, loading: i.loading })),
    [items],
  );
  /* Tab di Beranda adalah tautan ke Terminal. Pindah tanpa memuat ulang supaya sesi dan harga tetap hidup. */
  const go = (e: MouseEvent) => {
    if (at === "/terminal" || e.metaKey || e.ctrlKey || e.shiftKey || !(e.target as Element).closest("a.nx-itab")) return;
    e.preventDefault();
    router.push("/terminal");
  };
  return (
    <>
      <h1 className="nx-sr">{at === "/terminal" ? "Terminal" : "Beranda"}</h1>
      <div style={{ display: "contents" }} onClickCapture={go}>
        {at === "/terminal" ? (
          <InstrumentTabs items={tabs} value={sym} onChange={setSym} />
        ) : (
          <InstrumentTabs items={tabs} href={`${BASE_PATH}/terminal`} onChange={setSym} />
        )}
      </div>
    </>
  );
}

function Topbar() {
  const at = usePathname();
  const title = at.startsWith("/pengguna/") ? (at.endsWith("/jurnal") ? "Jurnal pengguna" : "Akun pengguna") : TITLES[at];
  const { screen } = useUi();
  return (
    <header className="nx-topbar">
      {title ? (
        <h1 className="title" style={{ paddingLeft: 8 }}>
          {title}
        </h1>
      ) : (
        <TopbarInstruments at={at} />
      )}
      <span className="nx-grow" />
      <FeedBadge />
      <Profile />
      {screen.layout === "desktop" ? (
        <>
          <Share />
          <Bell />
        </>
      ) : null}
    </header>
  );
}

function Shell({ children }: { children: ReactNode }) {
  const { screen, dialogs, toast, full } = useUi();
  const at = usePathname();
  const bare = full && at === "/terminal";
  const mobile = screen.layout === "mobile";
  const tablet = screen.layout === "tablet";
  return (
    <div
      id="layar"
      className={cx("ly", mobile ? "is-mob" : tablet ? `is-tab ${screen.land ? "is-land" : "is-port"}` : "is-desk")}
    >
      <div className={mobile ? "ly-body" : "ly-frame"} inert={dialogs > 0}>
        {mobile ? (
          <>
            <Alert />
            <NewVersion />
            {children}
            {bare ? null : <Nav />}
          </>
        ) : (
          <>
            {bare ? null : (
              <div className="nx-rail">
                <div className="ly-logo">
                  <Wordmark width={62} />
                </div>
                <Nav rail />
                <div className="ly-rail-end">
                  {tablet ? (
                    <>
                      <Share />
                      <Bell />
                    </>
                  ) : null}
                  <Kill />
                </div>
              </div>
            )}
            <main className="ly-main">
              {bare ? null : <Topbar />}
              <Alert />
              <NewVersion />
              {children}
            </main>
          </>
        )}
      </div>
      <Panels />
      {toast ? (
        <div role="status" className="label ly-toast">
          {toast}
        </div>
      ) : null}
    </div>
  );
}

/** Indikator ringkas sambungan feed harga langsung dan usia tick terakhir. */
export function FeedBadge() {
  const link = useLink();
  const quote = useStatus().data?.quote;
  const now = useNow(1_000);
  const f = feedHealth(link, quote, now);
  return (
    <span role="img" className={cx("nx-beat nx-num", `is-${f.tone}`)} title={f.detail} aria-label={f.detail}>
      <i aria-hidden />
      <span>{f.label}</span>
    </span>
  );
}

/** Di mobile pemilih akun hanya ada di Beranda, jadi jenis akun diberi label di setiap layar lain. */
export function LiveTag() {
  const mode = useMode();
  return mode ? <ModeTag mode={mode} /> : null;
}
export function MobileTitle({ title, side }: { title: string; side?: ReactNode }) {
  return (
    <div className="ly-title">
      <h1 className="title">{title}</h1>
      <span className="caption nx-num ly-side">
        {side}
        <LiveTag />
      </span>
    </div>
  );
}
