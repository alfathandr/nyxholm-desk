"use client";

import { MarketCard } from "@/components/ui/account";
import { Sk } from "@/components/ui/base";
import { Wordmark } from "@/components/ui/share";
import { clock } from "@/lib/format";
import { marketCards } from "@/lib/tamu";
import { Failed, GuestPill, Login, Notice, pathOf, Stale, useBoard } from "./data";
import styles from "./tamu.module.css";

export function GuestHome() {
  const board = useBoard();
  return (
    <div className={styles["home"]}>
      <header className={styles["head"]}>
        <Wordmark width={84} />
        <span className="nx-grow" />
        <GuestPill />
        <Login />
      </header>
      <main className={styles["main"]}>
        <h1 className="title">Pilih instrumen</h1>
        {board.data ? (
          <>
            {board.isError ? <Stale at={clock(board.dataUpdatedAt, true)} /> : null}
            <div className={styles["cards"]}>
              {marketCards(board.data, pathOf).map((c) => (
                <MarketCard key={c.symbol} {...c} />
              ))}
            </div>
            {board.data.limited ? (
              <p className="caption nx-muted">Saat ini hanya instrumen yang sedang ditradingkan yang bisa dilihat.</p>
            ) : null}
          </>
        ) : board.isError ? (
          <Failed error={board.error} again={() => void board.refetch()} />
        ) : (
          <div className={styles["cards"]} role="status" aria-label="Memuat instrumen">
            {[0, 1, 2, 3].map((i) => (
              <div key={i} className="nx-card nx-sk-box" style={{ height: 204 }}>
                <div className="nx-row">
                  <Sk w={44} h={44} round />
                  <Sk w={96} h={18} />
                </div>
                <Sk w="100%" h={72} />
                <Sk w="60%" />
              </div>
            ))}
          </div>
        )}
        <Notice />
      </main>
    </div>
  );
}
