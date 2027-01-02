/**
 * Galeri komponen, khusus pengembangan dan tidak pernah ikut build aplikasi.
 *
 *   pnpm galeri            galeri desain dengan komponen TSX dari src/, http://localhost:4400/galeri.html
 *   /asli/galeri.html      galeri desain asli, sebagai pembanding
 *
 * Halaman dan data contohnya memakai pratinjau di docs/desain. Bot dan mode yang sudah dihapus dari aplikasi
 * dibuang dari data contoh kedua sisi, lalu hanya bundel React dan komponennya yang ditukar, jadi keduanya
 * selalu dirender dengan data yang sama.
 */
import { createReadStream } from "node:fs";
import { mkdir, readFile, stat, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const design = join(root, "docs/desain/design-system");
const out = join(root, ".galeri");
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2" };

export async function buildGallery() {
  await mkdir(out, { recursive: true });
  await writeFile(
    join(out, "entry.js"),
    `import * as React from "react"; import { createRoot } from "react-dom/client"; import * as UI from "../src/components/ui";
     window.React = React; window.ReactDOM = { createRoot }; window.NyxTrade = UI;`,
  );
  await build({
    root,
    configFile: false,
    logLevel: "error",
    define: { "process.env.NODE_ENV": '"production"', "process.env.NYXTRADE_BASE_PATH": '""', "process.env.NYXTRADE_BUILD": '"galeri"' },
    build: {
      outDir: join(out, "dist"),
      emptyOutDir: true,
      lib: { entry: join(out, "entry.js"), formats: ["iife"], name: "NyxGaleri", fileName: () => "bundle.js" },
    },
  });
}

/** Desain masih memuat bot dan mode yang sudah dihapus. Pilihan mode di pengaturan bot juga sudah tidak ada. XAUUSD kini menerima Limit dan Stop. */
const current = (html) =>
  html
    .replace(/hyper_scalper:(\{[^}]*\}|\[[^\]]*\]|"[^"]*"),/g, "")
    .replace(/(?<!bot:)"hyper_scalper",/g, "")
    .replaceAll('"shadow","demo_sim",', "")
    .replaceAll("hyper_scalper", "mm_hunter")
    .replaceAll('"demo_sim"', '"live"')
    .replaceAll('types:["market"],', "")
    .replace("</head>", '<style>.nx-field:has([aria-label="Jenis aktif"]){display:none}</style></head>');
/** Bundel desain: tanpa bot itu di saringan chart dan tanpa ikonnya di daftar ikon. Label akun real sekarang "Real". */
const currentBundle = (js) => js.replace('"hyper_scalper",', "").replace(/,scalper:\w+/, "").replaceAll('live:"Live"', 'live:"Real"');
const page = (html) =>
  html
    .replace(/<script src="[^"]*vendor\/[^"]*"><\/script>/g, "")
    .replace(/<script src="[^"]*bundle\.js"><\/script>/, '<script src="/_src/bundle.js"></script>')
    .replace(/href="[^"]*tokens\.css"/, 'href="/_src/tokens.css"')
    .replace(/href="[^"]*bundle\.css"/, 'href="/_src/ui.css"');

export function serveGallery(port = 4400) {
  const server = createServer(async (req, res) => {
    const path = normalize(decodeURIComponent(new URL(req.url, "http://x").pathname));
    const source = {
      "/_src/bundle.js": join(out, "dist/bundle.js"),
      "/_src/tokens.css": join(root, "src/styles/tokens.css"),
      "/_src/ui.css": join(root, "src/styles/ui.css"),
    }[path];
    const original = path.startsWith("/asli/") || path.startsWith("/desain/");
    const font = path.startsWith("/_src/fonts/");
    const file =
      source ??
      (font
        ? join(root, "src/styles", path.slice(5))
        : path.startsWith("/desain/")
          ? join(root, "docs", path)
          : join(design, original ? path.slice(5) : path));
    try {
      if (!(await stat(file)).isFile()) throw new Error("bukan berkas");
      const type = TYPES[extname(file)] ?? "application/octet-stream";
      res.writeHead(200, { "content-type": type, "cache-control": "no-store" });
      if (type.startsWith("text/html") && !path.startsWith("/desain/")) {
        const html = current(await readFile(file, "utf8"));
        res.end(original ? html : page(html));
      } else if (path === "/asli/components/bundle.js") res.end(currentBundle(await readFile(file, "utf8")));
      else createReadStream(file).pipe(res);
    } catch {
      res.writeHead(404).end();
    }
  });
  return new Promise((done) => server.listen(port, "127.0.0.1", () => done(server)));
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  await buildGallery();
  await serveGallery();
  console.log("Galeri: http://localhost:4400/galeri.html  Pembanding: http://localhost:4400/asli/galeri.html");
}
