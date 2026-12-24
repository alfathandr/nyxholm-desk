import { expect, it } from "vitest";
import { isIos } from "@/lib/pwa";

it("mengenali iPhone dan iPad, tidak Mac dan Android", () => {
  expect(isIos("Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X)", 5)).toBe(true);
  expect(isIos("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", 5)).toBe(true);
  expect(isIos("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", 0)).toBe(false);
  expect(isIos("Mozilla/5.0 (Linux; Android 15)", 5)).toBe(false);
});
