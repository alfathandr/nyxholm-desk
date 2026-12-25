# Status

Dokumen ini menggambarkan frontend yang disalin dari `nyxholm-trading`. Fase backend ada di `docs/status.md` di akar repo.

Diperbarui: 25 Desember 2026.

| Fase | Isi | Status |
|---|---|---|
| 0 | Pemeriksaan, pemetaan, dokumen | Selesai |
| 1 | Fondasi: kerangka, token, komponen, klien API, mock | Selesai |
| 2 | Login dan sesi | Selesai |
| 3 | Semua layar, baca saja | Selesai |
| 4 | Aksi di akun `real` dan `demo_sim` | Selesai, daftar uji pemilik di `deploy.md` |
| 5 | PWA | Selesai, daftar uji di `deploy.md` |
| 6 | Tamu dan berbagi gambar | Berbagi gambar selesai dikerjakan, daftar uji di `deploy.md`. Halaman tamu selesai dan berjalan terbatas sampai KB-1 (K14) |
| 7 | Siap rilis | Selesai dikerjakan, menunggu konfirmasi dan pengaturan pemilik di `deploy.md` |

## Audit sebelum deploy

- Kontrak: 118 tipe dan semua panggilan API dicocokkan dengan gateway dan engine Nyxholm. Tidak ada path, metode, atau field yang salah.
- `e2e/rapi.spec.ts` memeriksa isi kartu tidak keluar dan tidak saling menimpa, dengan angka sebesar akun live yang ramai, dari 320 sampai 1280 px, serta kerangka selama data dimuat.
- Tabel posisi merapat bertahap sampai muat (`useFit` di `ui/trade.tsx`), karena kolom aksinya menempel di kanan.
- Ponsel mendatar: chart di kiri, order dan AI di kanan.
- Chart pendek melepas label level terjauh dari harga. Label order selalu tetap.

## Lingkungan sesi

| Alat | Versi atau keadaan |
|---|---|
| Node | 22.24.0 |
| pnpm | 10.28.0 |
| Go | 1.27.5 |
| Python | 3.13.18, dengan `uv` |
| Docker | Daemon 29.10.2, berhasil dinyalakan manual dengan `dockerd`. Image berhasil dibangun dan dijalankan |
| Chromium | Terpasang di `/opt/pw-browsers`, dipakai lewat Playwright |
| Jaringan | `app.alfathandr.tech` sekarang ada di daftar host yang diizinkan. `GET /v1/public/trading/chart` dipanggil sekali pada 24 Desember 2026: aktif, 300 candle, bentuknya sesuai kontrak |

Versi utama yang disamakan dengan web lama: Next 16.4.6, React 19.3.1, TypeScript 6.0.3, Vitest 5.1.0, Playwright 1.65.1, `lightweight-charts` 5.4, `@tabler/icons-react` 3.52.0.

## Keputusan

| No | Keputusan | Alasan |
|---|---|---|
| K1 | Aplikasi di root hostnya sendiri, di-deploy terpisah. `/login` lalu `/` | Keputusan pemilik, 24 Desember 2026. `/v1` di host itu diteruskan Traefik ke gateway Nyxholm yang sama, `integrasi.md` bagian 1 |
| K2 | Chat AI dipakai apa adanya, termasuk eksekusi order di akun `real` | Keputusan pemilik, 24 Desember 2026. Aturannya ada di backend |
| K3 | Teks kill switch di desain diganti | Kill switch menutup posisi, `integrasi.md` bagian 5 nomor 4 |
| K4 | `QuickOrder` ditambah baris Stop Loss | Backend mewajibkan SL, desain tidak menampilkannya |
| K5 | Bias, keyakinan, tren, dan dampak kalender disembunyikan | Tidak dikirim backend |
| K7 | Frontend menyesuaikan backend dan desain. Tidak ada fitur tambahan | Keputusan pemilik, 24 Desember 2026 |
| K8 | Galeri memakai pratinjau di `docs/desain` dengan bundel TSX, bukan rute aplikasi | Data pembandingnya sama persis, dan kode galeri tidak bisa ikut ke produksi |
| K9 | Log penutupan posisi di `recentLogs` (`providerLabel: system`, `status: ok`) tidak tampil sebagai keputusan AI | Engine mencatatnya untuk semua posisi, termasuk yang ditutup manual |
| K10 | Akun `real` dan `demo_sim` sama-sama berfungsi penuh | Keputusan pemilik, 24 Desember 2026 |
| K11 | Buy dan Sell cepat langsung terkirim saat ditekan, juga di akun `real` | Keputusan pemilik. SL dan TP terlihat di bawah tombol sebelum ditekan |
| K12 | Ikon PWA: tulisan "Nyxholm" putih di latar gelap bergradien, dari desain | Keputusan pemilik. Dikerjakan di Fase 5 |
| K13 | "Stop bot" di rail dan "Hentikan semua bot" membuka dialog "Hentikan bot" berisi "Hentikan bot saja" dan "Tutup semua posisi" | Pemilik menyerahkan pilihan kata. Yang kedua menjalankan kill switch dan akibatnya ditulis di dialog |
| K14 | Halaman tamu dibangun sekarang di `/tamu`, dan backend disiapkan lewat `docs/prompt-backend-tamu.md`. Selama `board` belum ada, halaman memakai chart publik yang sudah ada | Keputusan pemilik |
| K15 | Tombol Keluar ada di menu pemilih akun | Pemilik menyerahkan letaknya |
| K16 | Dua tingkat kunci tombol | Membuka order dan "SL ke entry" terkunci saat offline, harga basi, atau sambungan putus. Menutup posisi, mengubah SL dan TP, membatalkan order, menghentikan bot, dan chat hanya terkunci saat offline atau sesi Access habis, karena menahannya menambah risiko |
| K17 | Tidak ada pengulangan otomatis. Bila jawaban hilang, posisi dan order diperiksa sampai tiga kali. Tekan lagi dalam 2 menit memakai `Idempotency-Key` yang sama | Exness mengenali kunci yang sama. Simulator tidak, jadi pemeriksaan daftar tetap perlu |
| K18 | Tiket Limit atau Stop tidak pernah berubah sendiri menjadi market | Ditemukan saat uji dengan engine asli: izin pending berubah saat tiket terbuka |
| K19 | Versi baru menunggu tombol "Muat ulang" di pita atas. Tab lain tidak ikut dimuat ulang | Brief bagian 7. Muat ulang paksa bisa membuang isi tiket |
| K20 | Saat offline yang muncul adalah halaman offline, bukan layar dengan data lama | Data akun tidak disimpan di perangkat. Layar yang sedang terbuka tetap menampilkan data terakhir dengan peringatan |
| K21 | Ajakan memasang hanya ada di menu akun | Brief meminta ajakan yang tidak mengganggu, dan desain tidak punya layarnya |
| K22 | Kembali ke depan setelah 5 detik atau lebih: tombol terkunci sampai sambungan dan data baru datang | Ponsel membekukan halaman di latar, dan socket bisa mati tanpa kabar |
| K23 | Push, badge, dan wake lock tidak dipasang | Push menunggu KB-14. Badge dan wake lock tidak ada di desain |
| K24 | Gambar order tanpa R mencetak perubahan harga dari entry. SL, TP, R:R, dan durasi yang tidak dikirim backend tidak dicetak | R hanya ada untuk bot Python, KB-5 |
| K25 | Persen di gambar portfolio memakai saldo awal periode, sama dengan kartu Performa. Bila ada setoran atau penarikan, persennya kosong dan panel menyebut alasannya | Saldo awal tidak bisa dihitung mundur |
| K26 | Isi gambar dibekukan saat panel dibuka. Nominal, lot, SL, dan TP mati sejak awal. Nama akun tidak pernah dicetak | Gambar tidak boleh berubah di antara melihat dan mengirim |
| K27 | "Bagikan" memakai menu berbagi, lalu clipboard, lalu unduhan. "Simpan" selalu mengunduh | Mengikuti README `ShareSheet` di desain |
| K28 | Push ke `main` men-deploy ke `~/docker-deployment/nyxholm-trading` lewat GitHub Actions, dengan pola workflow Nyxholm | Keputusan pemilik, 25 Desember 2026. Menggantikan rencana awal tanpa deploy otomatis |
| K29 | Halaman dirender per permintaan | Nonce CSP harus baru setiap kali. Isinya tidak memuat data, dan semua layar dimuat di awal supaya pindah layar tetap bisa saat offline |
| K30 | Candle naik, volume, dan volume per harga berwarna biru (`--chart-candle-up`), berbeda dari desain | Keputusan pemilik, 25 Desember 2026. Tombol Buy, PnL, dan garis TP tetap hijau |
| K31 | Nama model dan penyedia AI tidak ditampilkan di aplikasi ini: judul layar AI, perintah `/model`, catatan router di log, dan pesan galat siklus | Keputusan pemilik, 25 Desember 2026. Jawaban chat yang menyebut modelnya sendiri tidak disaring, selain nama Hermes |
| K32 | Chart: selama skala otomatis, candle hanya bergeser kiri kanan. Setelah skala harga ditarik, chart bebas digeser ke segala arah sampai tombol Auto ditekan. Skala harga dan skala waktu ditarik untuk mengubah rentang, dua ketukan mengembalikannya. Candle lama terlihat di belakang label dan di depan volume per harga | Keputusan pemilik, 25 Desember 2026 |
| K33 | Riwayat: terbaru di atas, dipisah per hari WIB. Cuplikan dua trade di Beranda tanpa judul hari | Keputusan pemilik, 25 Desember 2026 |
| K34 | Ukuran aplikasi 92% dari desain lewat `UI_ZOOM` di `src/lib/desk/layout.ts` dan `.ly` di `layar.css`. Berlaku juga di halaman tamu. Halaman login tetap. Tombol di perangkat sentuh tetap minimal 44 px | Keputusan pemilik, 25 Desember 2026 |
| K35 | Penggaris dan order block menghitung uang dalam mata uang akun dengan lot order cepat yang sedang terpasang. Order block adalah gambar rencana, tidak mengirim order | Keputusan pemilik, 25 Desember 2026 |
| K36 | Target rencana keluar yang sudah kena tidak ditampilkan. SL yang berlaku (SL, BE, SL+, trailing) tetap terlihat | Keputusan pemilik, 25 Desember 2026 |
| K37 | Layar pantau di Terminal desktop: dua sampai empat instrumen dengan lima susunan. Hanya melihat, instrumen aktif tidak berubah | Keputusan pemilik, 25 Desember 2026 |
| K38 | Teks di dalam chart 10 px di ponsel (`dense`), lebih kecil dari desain, supaya candle mendapat ruang lebih | Keputusan pemilik, 25 Desember 2026 |
| K39 | Rekomendasi Entry: kotak entry, SL, dan TP dari sinyal terakhir strategi bot MM Hunter, dihitung server lewat `backtest` dengan setelan yang tersimpan. Nama botnya tidak disebut di layar. Tetap tampil saat bot mati, dijeda, atau cooldown. Hanya indikator, tidak pernah mengirim order. Yang ditimpa hanya ukuran lot, supaya sinyal tidak hilang karena batas risiko. Bot sumbernya satu konstanta `SIGNAL_BOT` di `src/lib/desk/data.ts` | Keputusan pemilik, 25 Desember 2026 |
| K40 | Fixed Range Volume Profile sebagai alat gambar: 24 tingkat harga, value area 70%, POC, VAH, dan VAL | Keputusan pemilik, 25 Desember 2026 |
| K41 | Chart tamu memakai alat gambar, layar pantau, dan indikator yang sama dengan chart pemilik. Uang di gambar tamu dihitung dari 0,01 lot kontrak standar dalam USD, tidak terkait akun pemilik | Keputusan pemilik, 25 Desember 2026 |
| K42 | Tombol "Simpan gambar" tidak tampil di ponsel dan chart tamu, supaya semua tombol lain muat dengan ukuran 44 px | Fungsinya memang belum ada |
| K43 | Pola candle: Sweep dan Tweezer dari server (instrumen aktif), Engulfing dan Hammer atau Shooting Star dihitung di browser, hanya di dekat level penting, FVG, atau ujung 20 candle terakhir, dan tidak di M1. Huruf berarti menunggu, "Sweep Buy" dan sejenisnya berarti candle berikutnya sudah tutup dan mengonfirmasi, huruf pudar berarti gagal. Warna Buy dan Sell mengikuti warna candle naik dan turun. Sweep memakai aturan konfirmasi `confirmationCandle` bot, pola lain harus tutup melewati ujung candle polanya. Hanya informasi, tidak mengirim order | Keputusan pemilik, 25 Desember 2026 |
| K44 | Legenda simbol di kanan atas chart, bisa disembunyikan dan pilihannya diingat. Di ponsel tertutup sejak awal. Tidak ada di layar pantau | Keputusan pemilik, 25 Desember 2026 |
| K45 | Level, garis order, dan garis AI di luar rentang harga yang terlihat tidak ditampilkan, dan muncul di harganya sendiri saat chart diperkecil | Keputusan pemilik, 25 Desember 2026 |
| K46 | Legenda memberi angka 1 sampai 5 pada setiap baris dan, di bawah garis pemisah, memuat level dan indikator yang sedang menyala, dikelompokkan menurut dampaknya: berbalik atau jebol, pantulan, penarik harga, arah tren. Angkanya penilaian umum, bukan hitungan dari data pasar. Tertutup sejak awal di ponsel dan di chart yang lebarnya di bawah 640 px | Permintaan pemilik, 25 Desember 2026 |
| K47 | Pola candle bisa ditekan. Selama menunggu konfirmasi muncul lonceng, dan setelah terkonfirmasi muncul kotak entry, SL, BE, dan TP. Kotaknya hanya gambar, tidak mengirim order. SL di balik ujung pola dan likuiditas yang menempel di sana, TP di depan level kuat pertama yang jaraknya 1,5 sampai 4 kali jarak SL. Tanpa level seperti itu TP dua kali jarak SL, dan keterangannya mengatakan itu. Ini aturan frontend di `lib/desk/setup.ts`, bukan angka dari server | Permintaan pemilik, 26 Desember 2026 |
| K48 | Tiga suara notifikasi dibuat di browser: Open Order, Loss, Take Profit. Dipakai untuk pola, Rekomendasi Entry, dan posisi yang terbuka atau kena BE, SL+, TP, SL. Rekomendasi Entry dan posisi menyala sejak awal untuk pemilik. Notifikasi hanya berjalan selama aplikasi terbuka, push tetap menunggu KB-14 | Permintaan pemilik, 26 Desember 2026 |
| K49 | Notifikasi tamu mati sejak awal, disimpan di perangkat tamu itu, dan tidak dikirim ke server, jadi hanya yang menyalakan yang menerimanya. Isinya pola candle dan Rekomendasi Entry (setelah KB-16), tanpa posisi pemilik | Permintaan pemilik, 26 Desember 2026 |
| K50 | Fibonacci menampilkan 1 di titik awal tarikan, 0,786 sampai 0 ke arah tarikan, dan perpanjangan 1,272 sampai 4,236 ke arah sebaliknya, garisnya putus-putus | Permintaan pemilik, 26 Desember 2026 |
| K51 | Pola yang setup-nya sudah selesai (kena TP, SL, keluar di BE, atau lewat waktu) diredupkan dan namanya tidak ditulis lagi. Masih bisa ditekan untuk melihat hasilnya. Setiap akhir setup dan rekomendasi, termasuk yang lewat waktu, diberitahukan dengan ajakan menutup posisi bila masih terbuka | Permintaan pemilik, 26 Desember 2026 |
| K52 | Kotak Rekomendasi Entry muncul sendiri di setiap sinyal baru dan bisa ditutup. Yang ditutup meninggalkan simbol lampu di candle sinyalnya. Namanya di atas atau di bawah kotak | Permintaan pemilik, 26 Desember 2026 |
| K53 | Label rencana order (TP, SL+, Trailing, BE, SL) di kiri kotaknya. Untung rugi berjalan dan nama level tetap tampil di kanan. Bila di kiri tidak ada tempat, label tetap di kanan | Permintaan pemilik, 26 Desember 2026 |
| K6 | `buka-di-sini.html` dari zip tidak disalin | Tidak ada di daftar folder yang diminta |

## Penghalang

Aplikasi sudah terpasang di `trade.alfathandr.tech` (25 Desember 2026). Login butuh host itu di aplikasi Cloudflare Access Nyxholm dan di `NYX_EXTRA_ORIGINS`. Arti tiap pesan ada di `deploy.md`.

## Belum diuji

- Exness sungguhan. Mode `real` diuji dengan gateway dan engine asli yang tersambung ke Exness tiruan lokal: REST dan WebSocket ditiru dari kontrak di `apps/trading-engine/tests`. Perilaku broker asli seperti slippage, requote, dan batas permintaan bisa berbeda.
- Order yang dibuka sendiri oleh bot dan AI Autopilot. Saklar, mode, dan status sudah diuji di engine asli, tetapi tidak ada sinyal yang sampai membuka posisi.
- Chat dengan AI sungguhan. Engine asli menjawab lewat aplikasi, tetapi tanpa penyedia AI.
- Traefik di VPS. Label sudah diuji dengan Traefik 3.5 lokal dan dua layanan tiruan sebagai gateway dan web lama.
- Login di host baru di balik Cloudflare Access sungguhan. Pengalihannya baru disimulasikan.
- Passkey di perangkat fisik. Pengujian memakai authenticator virtual Chromium.
- Kedua tahap KB-15.
- Menu berbagi, clipboard, dan unduhan di Android, iOS, dan browser desktop sungguhan. Di test, menu berbagi dan clipboard ditiru, unduhannya nyata di Chromium.
- Durasi, SL awal, dan R di gambar trade bot Python dengan data engine asli, karena belum ada bot yang membuka posisi.
- Workflow deploy ke VPS. `ci.yml` sudah berjalan di GitHub, dan `deploy.sh` diuji di Docker lokal: pasang, tag tidak ada, versi tidak sehat, dan kembali otomatis. Langkah SSH dan GHCR baru berjalan setelah PR digabung.
- Alat gambar, penggaris, geser skala, dan layar pantau di layar sentuh sungguhan dan dengan harga akun Live. Pengujiannya memakai data mock di Chromium.
- Rekomendasi Entry dengan setelan MM Hunter yang tersimpan di server. Hitungannya sudah diuji di engine asli dengan candle buatan, dan tampilannya dengan data mock.
- Keuntungan setup dari pola candle. Aturan SL dan TP dihitung pada 300 candle M5 dan M15 BTCUSD dan XAUUSD dari produksi: 36 setup, hasilnya hampir impas (+0,4R). Sampelnya kecil dan levelnya level hari itu, jadi ini bukan bukti strategi yang menguntungkan.
- Suara notifikasi di ponsel sungguhan, termasuk iPhone dalam mode senyap dan aplikasi di latar belakang.
- PWA di perangkat sungguhan: pemasangan Android dan iOS, passkey dan Cloudflare Access di aplikasi yang terpasang, keyboard virtual, dan tarik untuk memuat ulang. Safe area baru disimulasikan di Chromium.

## Perintah

| Perintah | Kegunaan |
|---|---|
| `pnpm lint`, `pnpm typecheck`, `pnpm test`, `pnpm build` | Pemeriksaan wajib |
| `pnpm e2e --trace off` | Setelah `pnpm build`. Banding piksel komponen dan layar dengan desain, interaksi, login dengan mock, axe |
| `NYX_GATEWAY_BIN=... NYX_LAMA_DIR=... pnpm e2e --trace off` | Login dan sesi ke gateway asli bersama web lama. Cara membangunnya di bawah |
| `pnpm galeri` | Galeri TSX di `/galeri.html`, desain asli di `/asli/galeri.html`, port 4400 |
| `pnpm mock` | Mock API di port 4401, skenario di `tests/mock/server.ts` |
| `NYX_GATEWAY_URL=http://127.0.0.1:4401 pnpm dev` | Aplikasi dengan mock, dibuka lewat `localhost`. Host selain localhost ditolak |

## Menguji ke gateway asli

Semua keluaran build berada di luar clone repo lama. `KERJA` adalah folder kosong di luar kedua repo.

```bash
cd <clone nyxholm>/apps/gateway && go build -mod=readonly -tags e2e -o "$KERJA/gateway-e2e" ./cmd/e2e
```

```bash
mkdir "$KERJA/lama" && git -C <clone nyxholm> archive HEAD | tar -x -C "$KERJA/lama" && cd "$KERJA/lama" && pnpm install --frozen-lockfile && pnpm --dir apps/web build
```

```bash
NYXTRADE_BASE_PATH=/nyxtrade pnpm build && NYX_GATEWAY_BIN="$KERJA/gateway-e2e" NYX_LAMA_DIR="$KERJA/lama/apps/web" pnpm e2e --trace off
```

`scripts/satu-origin.mjs` menjalankan ketiganya di `http://localhost:3100` dengan pembagian path seperti Traefik.

Test sesi bersama web lama memakai build `NYXTRADE_BASE_PATH=/nyxtrade`, karena berbagi origin. Test di root, termasuk host yang belum diterima gateway, memakai build biasa tanpa web lama:

```bash
pnpm build && NYX_GATEWAY_BIN="$KERJA/gateway-e2e" pnpm e2e --trace off
```

Trading memakai `cmd/gateway` mode dev dan salinan engine dari `git archive`. Kode engine tidak diubah. Untuk `demo_sim`, harga buatan dimasukkan lewat `market_data.publish_tick` dari skrip luar. Untuk `real`, skrip luar mengisi `_exness_transport` dengan `httpx.MockTransport` dan `_ws_connect` dengan WebSocket tiruan, seperti test engine sendiri, lalu dua akun berkunci palsu didaftarkan di gateway lokal. Gateway perlu `NYX_TRADING_EGRESS_PROXY_ADDR=127.0.0.1:8091` dan engine `NYX_TRADING_AI_BRIDGE_URL=http://127.0.0.1:8091`. Tidak ada panggilan ke Exness.

## Penyimpanan lokal

`nyxtrade.gambar.{simbol}` untuk gambar di chart, `nyxtrade.chart` untuk pilihan indikator, `nyxtrade.pantau` untuk susunan layar pantau. Chart tamu memakai awalan `nyxtrade.tamu.` dan baru menulis setelah tamu menggambar, menekan Simpan layout, atau mengatur layar pantau. Tidak ada data akun atau token.

## Service worker

Sumbernya `src/pwa/sw.js`, disajikan `src/app/sw.js/route.ts` dengan penanda build di baris pertama. Satu cache per versi, `nyxtrade-aset-{build}`, berisi `/_next/static`, ikon, font, dan `offline.html`. Halaman dan `/v1` tidak disimpan. Penanda bisa ditetapkan lewat `NYXTRADE_BUILD` saat build, selain itu dipakai waktu build.

## Performa

Ponsel tiruan 390 px, CPU 4 kali lebih lambat, 9 Mbps, latensi 85 ms, tanpa cache, data mock, median tiga kali. Sesi sudah ada, jadi `/login` langsung pindah ke `/`:

| Halaman | LCP | CLS | Total Blocking Time | JavaScript |
|---|---|---|---|---|
| `/login` | 1,62 dtk | 0,08 | 274 ms | 305 KB |
| `/` | 1,42 dtk | 0,08 | 468 ms | 301 KB |
| `/terminal` | 1,29 dtk | 0,05 | 448 ms | 301 KB |

## Sisa kerja

1. Selesai: deploy, DNS, Access, dan login di host produksi berhasil pada 25 Desember 2026.
2. Daftar uji pemilik di `deploy.md`.
3. Halaman tamu: PR 138 di repo Nyxholm sudah di-merge dan `/tamu` sudah terbuka untuk umum. Halaman sudah diuji dengan gateway dan engine dari commit `9a59bc2` dalam mode `demo_sim` lokal dengan harga buatan. Isinya di host sungguhan belum diuji.
4. KB-16: rekomendasi entry dan Whale Walls di chart tamu menunggu backend. Promptnya di `docs/prompt-backend-rekomendasi.md`, dan frontend sudah siap.
5. Backend sampai commit `0758d1b` (PR 139) sudah dicocokkan: tidak ada endpoint atau bentuk jawaban yang hilang. Diuji di sesi dengan gateway dan engine asli dan Exness tiruan, bukan akun sungguhan. Pencocokan ini menemukan kesalahan lama di frontend: gateway tidak meneruskan `botId`, sehingga posisi dan riwayat bot (asal `PYTHON_BOT`) tertulis "Manual". Sekarang nama botnya dibaca dari catatan bot (`src/lib/desk/owners.ts`), atau "Bot Python" bila catatannya tidak ada.
