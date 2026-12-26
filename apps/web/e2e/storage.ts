import type { Page } from "@playwright/test";

/** Seluruh isi localStorage, sessionStorage, IndexedDB, Cache Storage, dan cookie yang bisa dibaca skrip. */
export const storageDump = (page: Page): Promise<string> =>
  page.evaluate(async () => {
    const out: unknown[] = [{ ...localStorage }, { ...sessionStorage }, document.cookie];
    for (const { name } of await indexedDB.databases()) {
      const db = await new Promise<IDBDatabase>((ok, no) => {
        const r = indexedDB.open(name!);
        r.onsuccess = () => ok(r.result);
        r.onerror = () => no(r.error);
      });
      for (const s of db.objectStoreNames)
        out.push(
          await new Promise((ok, no) => {
            const r = db.transaction(s).objectStore(s).getAll();
            r.onsuccess = () => ok([name, s, r.result]);
            r.onerror = () => no(r.error);
          }),
        );
      db.close();
    }
    for (const k of await caches.keys())
      for (const req of await (await caches.open(k)).keys()) out.push([k, req.url, await (await caches.match(req))?.text()]);
    return JSON.stringify(out);
  });
