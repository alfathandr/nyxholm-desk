import { request } from "./http";
import type { Journal, JournalDetail, JournalQuery } from "./types/journal";

const id = encodeURIComponent;
/** Jurnal akun Exness yang sedang aktif. Dengan `user`, milik pengguna lain: hanya admin yang dijawab, dan hanya membaca. */
export const journalApi = (user?: string) => {
  const base = user ? `/users/${id(user)}/trading/journal` : "/trading/journal";
  return {
    read: (q: JournalQuery & { offset?: number; limit?: number }, signal?: AbortSignal) =>
      request<Journal>(base, { query: { ...q }, ...(signal ? { signal } : {}) }),
    one: (position: string, signal?: AbortSignal) => request<JournalDetail>(`${base}/${id(position)}`, signal ? { signal } : {}),
  };
};
export const saveNote = (position: string, body: { note: string; rating: number | null; tags: string[] }) =>
  request<JournalDetail>(`/trading/journal/${id(position)}`, { method: "PUT", body });
export const saveDay = (day: string, note: string) =>
  request<{ day: string; note: string }>(`/trading/journal/days/${day}`, { method: "PUT", body: { note } });
