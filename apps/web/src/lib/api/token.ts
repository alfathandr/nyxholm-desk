/** Token akses hanya hidup di memori. Tidak pernah ditulis ke localStorage, sessionStorage, atau IndexedDB. */
let access: { token: string; expiresAt: number } | null = null;

export const token = {
  get: (): string | undefined => (access && Date.now() < access.expiresAt ? access.token : undefined),
  expiresAt: (): number => access?.expiresAt ?? 0,
  set(value: string, expiresAt: number): void {
    access = { token: value, expiresAt };
  },
  clear(): void {
    access = null;
  },
};
