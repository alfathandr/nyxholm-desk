import { expect, test } from "@playwright/test";
import { at } from "../base";
import { call, connect, home, invite, login, open } from "./bantu";

interface Position {
  id: string;
  instrument: string;
  openPrice: string;
  currentPrice: string;
  floatingPnl: string;
}
interface Status {
  instrument: string;
  quote?: { instrument: string; bid: string; ask: string } | null;
}
/** Satuan aset per lot, dan jarak Stop Loss yang masuk akal untuk instrumen itu. */
const NEW = [
  { symbol: "XAGUSD", lot: 5_000, digits: 3, stop: 0.4 },
  { symbol: "GBPUSD", lot: 100_000, digits: 5, stop: 0.002 },
  { symbol: "USDJPY", lot: 100_000, digits: 3, stop: 0.3 },
] as const;

/** Perak, pound, dan yen dari akun sampai order di engine asli. Untung USDJPY harus dalam dolar, bukan yen. */
test("XAGUSD, GBPUSD, dan USDJPY bisa dijadikan aktif, dibeli, dan nilainya dalam dolar", async ({ browser }) => {
  test.setTimeout(240_000);
  const contexts = [await open(browser), await open(browser)];
  const [admin, friend] = [await contexts[0]!.newPage(), await contexts[1]!.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Laras");
  await login(friend, made.email, made.password);
  await connect(friend, "10010009");
  await expect(home(friend)).toBeAttached({ timeout: 60_000 });

  for (const s of NEW)
    await test.step(s.symbol, async () => {
      expect((await call(friend, "PUT", "/trading/instrument", { instrument: s.symbol })).status).toBe(200);
      /* Batas bawaannya 0,01 lot. Dinaikkan supaya untung dalam yen dan dolar jelas bedanya. */
      const cap = { activeInstrument: s.symbol, maxLotPerTrade: "0.10", maxTotalLots: "0.10" };
      expect((await call(friend, "PUT", "/trading/risk-limits", cap)).status).toBe(200);
      let bid = 0;
      const read = async () => {
        const { body } = await call<Status>(friend, "GET", "/trading/status");
        return (bid = Number(body.quote?.instrument.startsWith(s.symbol) ? body.quote.bid : 0));
      };
      await expect.poll(read, { timeout: 30_000 }).toBeGreaterThan(0);
      const r = await call<{ positionId: string }>(friend, "POST", "/trading/positions", {
        instrument: s.symbol,
        side: "buy",
        volume: "0.10",
        stopLoss: (bid - s.stop).toFixed(s.digits),
      });
      expect(r, JSON.stringify(r.body)).toMatchObject({ status: 202, body: { status: "confirmed" } });

      const find = async () =>
        (await call<{ items: Position[] }>(friend, "GET", "/trading/positions")).body.items.find((p) => p.id === r.body.positionId);
      const p = (await find())!;
      expect(p.instrument).toMatch(new RegExp(`^${s.symbol}`));
      const move = (Number(p.currentPrice) - Number(p.openPrice)) * 0.1 * s.lot;
      expect(Math.abs(Number(p.floatingPnl) - (s.symbol === "USDJPY" ? move / Number(p.currentPrice) : move))).toBeLessThan(0.02);
      expect((await call(friend, "DELETE", `/trading/positions/${p.id}`)).status).toBeLessThan(300);
      await expect.poll(find, { timeout: 15_000 }).toBeUndefined();
    });

  await test.step("chart USDJPY terbuka dari bilah berisi tujuh instrumen", async () => {
    await friend.goto(at("/terminal"));
    await friend.getByRole("button", { name: /^USDJPY/ }).first().click();
    await expect(friend.locator(".nx-itabs").getByRole("button")).toHaveCount(7);
    await expect(friend.locator("canvas").first()).toBeVisible({ timeout: 30_000 });
  });

  await test.step("melihat XAUUSD tidak mengubah instrumen aktif di engine, konfirmasi yang mengubahnya", async () => {
    const active = async () => (await call<Status>(friend, "GET", "/trading/status")).body.instrument;
    await friend.getByRole("button", { name: /^XAUUSD/ }).first().click();
    const ask = friend.getByRole("button", { name: "Jadikan XAUUSD aktif" });
    await expect(ask).toBeVisible();
    expect(await active()).toMatch(/^USDJPY/);
    await ask.click();
    await friend.getByRole("alertdialog").getByRole("button", { name: "Jadikan aktif" }).click();
    await expect(ask).toHaveCount(0, { timeout: 30_000 });
    expect(await active()).toMatch(/^XAUUSD/);
  });
});
