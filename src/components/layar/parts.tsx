"use client";

import type { UseQueryResult } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useLayoutEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Button, Icon, IconButton } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { clock } from "@/lib/format";
import { reasonOf } from "@/lib/desk/views";
import { Skeleton, type Shape } from "./skeleton";
import { useUi } from "./ui-state";

export function Head({
  title,
  more,
  href,
  tall,
  end,
}: {
  title: string;
  more?: string;
  href?: string;
  tall?: boolean;
  end?: ReactNode;
}) {
  return (
    <div className={cx("ly-head", tall && "ly-head-48")}>
      <h2 className="heading">{title}</h2>
      {more && href ? (
        <Link href={href} className="label ly-more">
          {more} <Icon name="right" size={16} />
        </Link>
      ) : null}
      {end}
    </div>
  );
}

/** Judul dialog yang isinya kartu biasa, dengan tombol tutup. */
export const CardHead = ({ title, close, label }: { title: string; close: () => void; label: string }) => {
  const mobile = useUi().screen.layout === "mobile";
  return (
    <header className="nx-row" style={mobile ? { margin: "-8px -8px 4px 0" } : undefined}>
      <h2 className="heading nx-grow">{title}</h2>
      <IconButton variant="ghost" icon="close" label={label} onClick={close} />
    </header>
  );
};
export const Empty = ({ children }: { children: ReactNode }) => <div className="caption ly-empty">{children}</div>;

type Q = Pick<UseQueryResult, "data" | "isError" | "error" | "errorUpdateCount" | "dataUpdatedAt" | "refetch" | "isFetching">;
/**
 * Keadaan memuat dan gagal untuk satu panel. Bila data lama masih ada, datanya tetap tampil
 * bersama jam pengambilannya.
 */
export function Load({
  name,
  of,
  space,
  as = "card",
  children,
}: {
  name: string;
  of: Q | Q[];
  /** Perkiraan tinggi isinya, supaya bagian di bawahnya tidak bergeser setelah data datang. */
  space?: number | undefined;
  /** Bentuk kerangka yang tampil selama data pertama dimuat. */
  as?: Shape;
  children: ReactNode;
}) {
  const list = Array.isArray(of) ? of : [of];
  /* Percobaan ulang menghapus error dari query. Pesan terakhir disimpan supaya panel tidak berkedip ke "Memuat". */
  const reason = useRef<unknown>(null);
  const failed = list.find((q) => q.isError || (q.data === undefined && q.errorUpdateCount > 0));
  if (failed?.error) reason.current = failed.error;
  const missing = list.some((q) => q.data === undefined);
  if (missing && failed)
    return (
      <div role="alert" className="ly-empty">
        <div className="label nx-text">{name} gagal dimuat</div>
        <div className="caption">{reasonOf(reason.current)}</div>
        <Button
          variant="neutral"
          size="s"
          icon="refresh"
          loading={failed.isFetching}
          onClick={() => list.forEach((q) => q.errorUpdateCount > 0 && void q.refetch())}
        >
          Coba lagi
        </Button>
      </div>
    );
  if (missing) return <Skeleton name={name} as={as} space={space} />;
  return (
    <>
      {failed ? (
        <p role="status" className="caption ly-stale">
          {name} belum diperbarui. Data dari {clock(failed.dataUpdatedAt, true)} WIB.
        </p>
      ) : null}
      {children}
    </>
  );
}

/** Lembar bawah di mobile, kotak di tengah untuk tablet dan desktop. */
export function Dialog({
  label,
  title,
  max,
  wide,
  onClose,
  children,
}: {
  label: string;
  title?: string;
  /** Kotak lebar untuk panel berbagi. */
  wide?: boolean;
  max?: number;
  onClose: () => void;
  children: ReactNode;
}) {
  const { screen, holdDialog } = useUi();
  const ref = useRef<HTMLDivElement>(null);
  const mobile = screen.layout === "mobile";
  useLayoutEffect(() => {
    const from = document.activeElement as HTMLElement | null;
    const release = holdDialog();
    ref.current?.focus({ preventScroll: true });
    return () => {
      release();
      /* Tombol asal baru bisa difokuskan setelah isi halaman tidak lagi inert. */
      requestAnimationFrame(() => from?.isConnected && from.focus({ preventScroll: true }));
    };
  }, [holdDialog]);
  const latest = useRef(onClose);
  useEffect(() => {
    latest.current = onClose;
  });
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      latest.current();
    };
    window.addEventListener("keydown", k, true);
    return () => window.removeEventListener("keydown", k, true);
  }, []);
  const host = typeof document === "undefined" ? null : document.getElementById("layar");
  if (!host) return null;
  const head = title ? (
    <div className="ly-sheet-title">
      <h2 className="heading">{title}</h2>
      <IconButton variant="ghost" icon="close" label="Tutup panel" onClick={onClose} />
    </div>
  ) : null;
  return createPortal(
    <div ref={ref} role="dialog" aria-modal="true" aria-label={label} tabIndex={-1} className={mobile ? "ly-sheet" : "nx-modal"}>
      <div className={mobile ? "ly-scrim" : "nx-modal-scrim"} onClick={onClose} />
      <div
        className={mobile ? "ly-sheet-box" : cx("nx-modal-box", wide && "is-share")}
        style={max ? { maxHeight: max } : undefined}
      >
        {title ? (
          <div className="ly-sheet-card">
            {head}
            {children}
          </div>
        ) : (
          children
        )}
      </div>
    </div>,
    host,
  );
}

/** Tautan pil lebar, dipakai untuk pindah ke Terminal. */
export const Pill = ({
  children,
  go,
  style,
  onClick,
}: {
  children: ReactNode;
  go?: boolean;
  style?: React.CSSProperties;
  onClick?: () => void;
}) => (
  <Link href="/terminal" onClick={onClick} className={cx("label ly-pill", go && "ly-go")} style={style}>
    <Icon name="terminal" size={18} />
    {children}
  </Link>
);
