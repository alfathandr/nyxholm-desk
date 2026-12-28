import type { Page } from "@playwright/test";

/** Rekomendasi Entry mati secara bawaan. Ini menyalakannya sekali, seperti pengguna menekan tombol lampu. */
export const lampOn = (page: Page, key = "nyxtrade.chart") =>
  page.addInitScript((k) => {
    if (!localStorage.getItem(k)) localStorage.setItem(k, JSON.stringify({ hint: true, v: 3 }));
  }, key);
