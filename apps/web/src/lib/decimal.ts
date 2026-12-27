/** Hitungan harga sebagai desimal, tanpa float. Dipakai untuk nilai yang dikirim ke backend. */

const PATTERN = /^-?\d+(\.\d+)?$/;
function scaled(v: string, digits: number): bigint {
  const text = v.trim();
  if (!PATTERN.test(text)) throw new Error(`Bukan angka desimal: ${v}`);
  const [whole = "0", part = ""] = text.replace("-", "").split(".");
  /* Satu digit lebih, lalu dibulatkan setengah ke atas. */
  const n = BigInt(whole + part.slice(0, digits + 1).padEnd(digits + 1, "0"));
  const rounded = (n + 5n) / 10n;
  return text.startsWith("-") ? -rounded : rounded;
}
function text(n: bigint, digits: number): string {
  const s = String(n < 0n ? -n : n).padStart(digits + 1, "0");
  const body = digits ? `${s.slice(0, -digits)}.${s.slice(-digits)}` : s;
  return n < 0n ? `-${body}` : body;
}

/** `price + by`, dibulatkan ke `digits`. */
export const shift = (price: string, by: string, digits: number): string =>
  text(scaled(price, digits) + scaled(by, digits), digits);
/** Nilai dari pengatur angka di layar. Yang dikirim sama persis dengan yang tampil. */
export const fixed = (n: number, digits: number): string => n.toFixed(digits);
/** Dua nilai kosong dianggap sama. */
export const sameDecimal = (a: string | null | undefined, b: string | null | undefined, digits: number): boolean =>
  a && b ? scaled(a, digits) === scaled(b, digits) : !a && !b;
