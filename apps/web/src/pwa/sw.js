/*
 * Service worker Nyxholm Trading. Disajikan oleh src/app/sw.js/route.ts, yang menambahkan `BUILD` di baris pertama.
 * Hanya berkas statis yang disimpan. /v1 tidak pernah disentuh, dan tidak ada antrean aksi atau Background Sync.
 */
const PREFIX = "nyxtrade-";
const CACHE = `${PREFIX}aset-${BUILD}`;
const ROOT = new URL(self.registration.scope).pathname;
const OFFLINE = `${ROOT}offline.html`;
const FILES = ["figtree.woff2", "icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png"].map((f) => ROOT + f);

const fill = async () => {
  const cache = await caches.open(CACHE);
  await cache.addAll([OFFLINE, `${ROOT}figtree.woff2`].map((u) => new Request(u, { cache: "reload" })));
};

/* Tanpa skipWaiting di sini: versi baru menunggu persetujuan lewat banner. */
self.addEventListener("install", (e) => e.waitUntil(fill()));

self.addEventListener("activate", (e) =>
  e.waitUntil(
    (async () => {
      for (const k of await caches.keys()) if (k.startsWith(PREFIX) && k !== CACHE) await caches.delete(k);
      await self.clients.claim();
    })(),
  ),
);

self.addEventListener("message", (e) => {
  if (e.data === "versi") e.ports[0]?.postMessage(BUILD);
  if (e.data === "pakai") e.waitUntil(self.skipWaiting());
});

async function navigate(event) {
  try {
    const res = await fetch(event.request);
    /* Cache bisa dihapus browser kapan saja. Selagi online, halaman offline disimpan lagi. */
    event.waitUntil(caches.match(OFFLINE).then((hit) => hit ?? fill()).catch(() => undefined));
    return res;
  } catch {
    return (
      (await caches.match(OFFLINE).catch(() => undefined)) ??
      new Response("Anda sedang offline. Muat ulang setelah tersambung lagi.", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      })
    );
  }
}

async function cacheFirst(event) {
  const cache = await caches.open(CACHE).catch(() => null);
  const hit = await cache?.match(event.request, { ignoreVary: true });
  if (hit) return hit;
  const res = await fetch(event.request);
  /* Pengalihan berarti jawaban perantara, bukan berkasnya. */
  if (cache && res.status === 200 && res.type === "basic" && !res.redirected)
    event.waitUntil(cache.put(event.request, res.clone()).catch(() => undefined));
  return res;
}

self.addEventListener("fetch", (event) => {
  const { method, mode, url } = event.request;
  const { origin, pathname } = new URL(url);
  if (method !== "GET" || origin !== self.location.origin || pathname.startsWith("/v1/")) return;
  if (mode === "navigate") event.respondWith(navigate(event));
  else if (pathname.startsWith(`${ROOT}_next/static/`) || FILES.includes(pathname)) event.respondWith(cacheFirst(event));
  else if (pathname.endsWith("/figtree.woff2"))
    event.respondWith(
      caches
        .open(CACHE)
        .then((c) => c.match(`${ROOT}figtree.woff2`, { ignoreVary: true }))
        .then((hit) => hit ?? fetch(event.request)),
    );
});
