// @vitest-environment jsdom
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Markdown } from "@/components/ui/markdown";
import { expandHermesCommand, HERMES_COMMANDS } from "@/lib/api/hermes-chat";

describe("Markdown", () => {
  it("merender heading, tabel, daftar, kode, dan bold", () => {
    const sample = [
      "### Hasil Backtest",
      "| Bot | Win Rate | PnL |",
      "|---|---|---|",
      "| `mm_hunter` | **65%** | +$12.50 |",
      "",
      "- Parameter terbaik sudah diterapkan",
      "",
      "```json",
      '{"adxMax": 24}',
      "```",
    ].join("\n");
    render(<Markdown text={sample} />);
    expect(screen.getByText("Hasil Backtest").tagName).toBe("H4");
    expect(screen.getByRole("table")).toBeTruthy();
    expect(screen.getByText("mm_hunter").tagName).toBe("CODE");
    expect(screen.getByText("65%").tagName).toBe("STRONG");
    expect(screen.getByText("Parameter terbaik sudah diterapkan")).toBeTruthy();
    expect(screen.getByText('{"adxMax": 24}')).toBeTruthy();
  });

  it("menolak tautan javascript: untuk keamanan XSS", () => {
    const { container } = render(<Markdown text="[Klik](javascript:alert(1)) dan [Aman](https://trade.alfathandr.tech/tamu)" />);
    const links = container.querySelectorAll("a");
    expect(links.length).toBe(1);
    expect(links[0]?.getAttribute("href")).toBe("https://trade.alfathandr.tech/tamu");
    expect(container.textContent).toContain("Klik");
  });
});

describe("HERMES_COMMANDS", () => {
  it("memuat perintah lengkap dan mengembang perintah aksi dengan benar", () => {
    const cmds = HERMES_COMMANDS.map((c) => c.cmd);
    for (const req of ["/new", "/stop", "/status", "/bots", "/akun", "/risiko", "/backtest", "/tuning", "/wa", "/jurnal", "/model", "/help"]) {
      expect(cmds).toContain(req);
    }
    expect(expandHermesCommand("/new")).toBeNull();
    expect(expandHermesCommand("/stop")).toBeNull();
    expect(expandHermesCommand("/tuning mm_hunter BTCUSD")).toContain("mm_hunter BTCUSD");
    expect(expandHermesCommand("/tuning mm_hunter BTCUSD")).toContain("tanpa meminta konfirmasi");
  });
});
