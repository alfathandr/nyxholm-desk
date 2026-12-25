import type { BrowserContext, Page } from "@playwright/test";

/** Authenticator virtual Chromium. `resident`: isi satu passkey contoh untuk localhost. */
export async function addPasskeyDevice(context: BrowserContext, page: Page, resident = false): Promise<void> {
  const cdp = await context.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  const { authenticatorId } = await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2",
      ctap2Version: "ctap2_1",
      transport: "internal",
      hasResidentKey: true,
      hasUserVerification: true,
      isUserVerified: true,
      automaticPresenceSimulation: true,
      hasPrf: true,
    },
  });
  if (!resident) return;
  const { privateKey } = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const key = Buffer.from(await crypto.subtle.exportKey("pkcs8", privateKey)).toString("base64");
  await cdp.send("WebAuthn.addCredential", {
    authenticatorId,
    credential: {
      credentialId: Buffer.from("passkey-contoh-1").toString("base64"),
      isResidentCredential: true,
      rpId: "localhost",
      privateKey: key,
      userHandle: Buffer.from("pemilik").toString("base64"),
      signCount: 1,
    },
  });
}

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
