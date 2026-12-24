"use client";

/** Panel berbagi gambar. Isinya diambil sekali saat panel dibuka, supaya gambar tidak berubah sebelum dikirim. */
import { useState, type ReactNode } from "react";
import { ShareSheet } from "@/components/ui";
import type {
  ShareOrderData,
  ShareSheetProps,
  Symbol4,
} from "@/components/ui/types";
import {
  useAccount,
  useDesk,
  useHistory,
  usePositions,
  useShareBars,
  useShareTrade,
} from "@/lib/desk/data";
import {
  closedOrder,
  sharePortfolio,
  sharePosition,
  shareTrade,
} from "@/lib/desk/share";
import { useMode, usePositionViews, useTrades } from "@/lib/desk/views";
import { CardHead, Empty, Load } from "./parts";
import { useUi } from "./ui-state";

function Waiting({ title, children }: { title: string; children: ReactNode }) {
  const { close } = useUi();
  return (
    <section className="nx-card">
      <CardHead title={title} close={close} label="Tutup panel" />
      {children}
    </section>
  );
}
const Making = () => (
  <div role="status" className="caption ly-empty">
    Menyiapkan gambar
  </div>
);

export function SharePortfolio() {
  const { close, say } = useUi();
  const desk = useDesk();
  const mode = useMode();
  const [history, account] = [useHistory(), useAccount()];
  const [periods, setPeriods] = useState<NonNullable<
    ShareSheetProps["periods"]
  > | null>(null);
  if (!periods && history.data && account.data && mode)
    setPeriods(sharePortfolio(desk, history.data, mode));
  if (periods?.length)
    return (
      <ShareSheet
        kind="portfolio"
        periods={periods}
        onClose={close}
        onNotice={say}
      />
    );
  return (
    <Waiting title="Bagikan portfolio">
      <Load name="Performa" of={[history, account]}>
        {periods ? (
          <Empty>Riwayat terlalu panjang untuk dihitung.</Empty>
        ) : (
          <Making />
        )}
      </Load>
    </Waiting>
  );
}

function OrderSheet({
  symbol,
  data,
  missing,
}: {
  symbol: Symbol4 | undefined;
  data: ShareOrderData | null;
  missing: string | null;
}) {
  const { close, say } = useUi();
  if (data)
    return (
      <ShareSheet kind="order" data={data} onClose={close} onNotice={say} />
    );
  return (
    <Waiting title={`Bagikan ${symbol ?? "order"}`}>
      {missing ? <Empty>{missing}</Empty> : <Making />}
    </Waiting>
  );
}

export function SharePosition({ id }: { id: string }) {
  const desk = useDesk();
  const positions = usePositions();
  const p = usePositionViews().find((x) => x.id === id);
  const bars = useShareBars(p?.symbol, p ? Date.parse(p.raw.openedAt) : null);
  const [data, setData] = useState<ShareOrderData | null>(null);
  if (!data && p && bars) setData(sharePosition(desk, p, bars));
  return (
    <OrderSheet
      symbol={p?.symbol}
      data={data}
      missing={positions.data && !p ? "Posisi ini sudah ditutup." : null}
    />
  );
}

export function ShareTrade({ id }: { id: string }) {
  const desk = useDesk();
  const history = useHistory();
  const view = useTrades().find((x) => x.id === id);
  const order = closedOrder(view, history.data?.items ?? []);
  const { trade, ready } = useShareTrade(order);
  const opened = order?.openedAt ?? (trade ? Date.parse(trade.openedAt) : null);
  const bars = useShareBars(order?.symbol, opened, ready);
  const [data, setData] = useState<ShareOrderData | null>(null);
  if (!data && order && ready && bars)
    setData(shareTrade(desk, order, trade, bars));
  return (
    <OrderSheet
      symbol={order?.symbol}
      data={data}
      missing={history.data && !order ? "Data order ini tidak lengkap." : null}
    />
  );
}
