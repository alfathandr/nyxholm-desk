"use client";

import { useEffect, useState } from "react";
import { Wordmark } from "@/components/ui";
import { publicChart, type PublicChart } from "@/lib/api/auth";
import { price } from "@/lib/format";
import styles from "./masuk.module.css";

const REFRESH = 15_000;
const BARS = 84;

/** Garis penutupan candle, memenuhi kotak 100 x 100. */
export function curve(closes: number[]): string {
  if (closes.length < 2) return "";
  const lo = Math.min(...closes);
  const range = Math.max(...closes) - lo || 1;
  return closes
    .map((v, i) => `${i ? "L" : "M"}${((i * 100) / (closes.length - 1)).toFixed(2)} ${((1 - (v - lo) / range) * 100).toFixed(2)}`)
    .join("");
}

/** Panel hijau di layar masuk. Harga hanya dari chart publik, dan kosong bila pemilik mematikannya. */
export function MarketHero() {
  const [data, setData] = useState<PublicChart | null>(null);
  useEffect(() => {
    const abort = new AbortController();
    const load = () => {
      if (document.hidden) return;
      publicChart(abort.signal).then(setData, () => !abort.signal.aborted && setData(null));
    };
    load();
    const timer = setInterval(load, REFRESH);
    return () => {
      clearInterval(timer);
      abort.abort();
    };
  }, []);

  const closes = (data?.items ?? []).slice(-BARS).map((c) => Number(c.close));
  const last = data?.quote?.bid ?? data?.items.at(-1)?.close;
  const digits = last?.split(".")[1]?.length ?? 0;
  return (
    <div className={styles["hero"]}>
      <span className={styles["mark"]}>
        <Wordmark width={300} />
      </span>
      <svg className={styles["curve"]} viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden>
        <path d={curve(closes)} vectorEffect="non-scaling-stroke" />
      </svg>
      <div className={styles["prices"]}>
        {data && last ? (
          <span className={styles["price"]}>
            <span className="caption">
              {data.instrument}
              {data.quote && !data.quote.isStale ? "" : ", harga terakhir"}
            </span>
            <span className="num-md nx-num">{price(last, digits)}</span>
          </span>
        ) : null}
      </div>
    </div>
  );
}
