/** Sama dengan aturan di gateway. */
export const RULE = "12 sampai 128 karakter.";
export const goodLength = (p: string) => [...p].length >= 12 && [...p].length <= 128;
