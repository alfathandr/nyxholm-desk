// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BotSettings, ProfileSwitcher, Segmented, Stepper } from "@/components/ui";

afterEach(cleanup);

describe("Stepper", () => {
  const setup = () => {
    const onChange = vi.fn();
    render(<Stepper label="Stop Loss" value={4471.2} onChange={onChange} min={0} max={99999} step={0.01} digits={2} />);
    const type = (v: string) => {
      const i = screen.getByLabelText("Stop Loss");
      fireEvent.change(i, { target: { value: v } });
      fireEvent.blur(i);
    };
    return { onChange, type };
  };
  it("membaca angka Indonesia dan titik desimal", () => {
    const { onChange, type } = setup();
    type("4.480,50");
    type("4480.5");
    /* Berlaku saat diketik dan sekali lagi saat fokus pindah. */
    expect(onChange.mock.calls).toEqual([[4480.5], [4480.5], [4480.5], [4480.5]]);
  });
  it("mengabaikan isian yang bukan angka dan membatasi rentang", () => {
    const { onChange, type } = setup();
    type("abc");
    expect(onChange).not.toHaveBeenCalled();
    type("999999999");
    expect(onChange).toHaveBeenCalledWith(99999);
  });
});

it("Segmented berpindah dengan tombol panah", () => {
  const onChange = vi.fn();
  render(
    <Segmented
      label="Mode"
      options={[
        { value: "a", label: "A" },
        { value: "b", label: "B" },
      ]}
      value="a"
      onChange={onChange}
    />,
  );
  fireEvent.keyDown(screen.getByRole("radiogroup"), { key: "ArrowLeft" });
  expect(onChange).toHaveBeenCalledWith("b");
});

it("ProfileSwitcher tanpa akun tidak menampilkan apa pun", () => {
  const { container } = render(<ProfileSwitcher profiles={[]} value="x" />);
  expect(container.innerHTML).toBe("");
});

it("BotSettings memberi tahu field yang berubah dan memperingatkan instrumen kosong", () => {
  const onChange = vi.fn();
  const value = { enabled: false, instruments: [], aiGuard: false } as const;
  render(<BotSettings bot="mm_hunter" value={{ ...value, instruments: [] }} onChange={onChange} />);
  expect(screen.getByText(/Pilih minimal satu instrumen/)).toBeTruthy();
  fireEvent.click(screen.getByRole("switch", { name: "MM Hunter di XAUUSD" }));
  expect(onChange).toHaveBeenCalledWith({ ...value, instruments: ["XAUUSD"] }, "instruments");
});
