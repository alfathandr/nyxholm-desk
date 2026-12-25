# Nyxholm Trading: UI dan design system

Buka `buka-di-sini.html` di browser. Tidak perlu server atau instalasi.

| Folder | Isi |
|---|---|
| `ui/` | 33 layar interaktif: Mobile, Desktop, Tablet, Publik |
| `design-system/` | Token, komponen React, tipe TypeScript, dokumentasi, dan `galeri.html` |
| `gambar/` | Tangkapan layar semua layar (PNG, resolusi 2x) |
| `logo/` | Logo Nyxholm (SVG dan PNG) |

## Nama berkas di `ui/`

- Tanpa awalan: mobile. `D`: desktop. `T`: tablet potret. `TL`: tablet lanskap.
- `Masuk`, `Tamu`, `TamuChart`: halaman publik. `Main` adalah Beranda mobile.
- `data.js`, `desk.js`, `guest.js`: data contoh dan logika prototipe.
- `support.js`: mesin dari canvas Claude yang menjalankan berkas `.dc.html`. Hanya untuk membuka prototipe, jangan dibawa ke aplikasi.

## Memakai design system di aplikasi

1. Salin `design-system/tokens.css`, `design-system/fonts/`, dan `design-system/components/`.
2. Muat `tokens.css`, lalu `components/bundle.css`.
3. Impor komponen dari `components/src/index.js`. Butuh `react` dan `@tabler/icons-react`.
4. Pilih tema dengan `data-theme` di `<html>`: `dark`, `light`, atau `exness`.

Aturan pemakaian ada di `design-system/README.md`, tata letak di `design-system/Layout.md`, dan tiap komponen punya `README.md` sendiri.

Jalankan `npm install` lalu `npm run build` di `design-system/` untuk membuat ulang `components/bundle.js`.

## Catatan

- Semua angka, trade, dan jawaban chat adalah contoh. Belum ada sambungan ke backend.
- Berkas `.dc.html` adalah prototipe rancangan, bukan kode produksi. Yang dipakai ulang di aplikasi adalah isi `design-system/`.
