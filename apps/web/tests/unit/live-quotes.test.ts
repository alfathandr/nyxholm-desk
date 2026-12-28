import { expect, test } from "vitest";
import { applyLiveQuoteMessage, liveQuoteOf } from "@/lib/desk/link";

const quote = (instrument: string, bid: string, ask: string, ts: string) => ({
  instrument,
  bid,
  ask,
  mid: bid,
  spreadPrice: "0.20",
  spreadPoints: "20",
  spreadUsd: "0.20",
  source: "exness_ws",
  sourceTimestamp: ts,
  observedAt: ts,
  ageMs: 50,
  isStale: false,
});

test("live quote store accepts both tick and extra_tick messages per symbol", () => {
  applyLiveQuoteMessage({
    type: "tick",
    quote: quote("XAUUSDm", "3000.50", "3000.70", "2026-12-28T13:00:00Z"),
  });
  applyLiveQuoteMessage({
    type: "extra_tick",
    quote: quote("BTCUSDm", "95000.00", "95010.00", "2026-12-28T13:00:01Z"),
  });

  expect(liveQuoteOf("XAUUSD")?.bid).toBe("3000.50");
  expect(liveQuoteOf("BTCUSD")?.bid).toBe("95000.00");

  // Updating extra_tick for BTCUSD must not erase or change XAUUSD quote.
  applyLiveQuoteMessage({
    type: "extra_tick",
    quote: quote("BTCUSD", "95025.00", "95035.00", "2026-12-28T13:00:02Z"),
  });
  expect(liveQuoteOf("BTCUSD")?.bid).toBe("95025.00");
  expect(liveQuoteOf("XAUUSD")?.bid).toBe("3000.50");
});
