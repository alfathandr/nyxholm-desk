Nyxholm Trading adalah antarmuka trading pribadi untuk empat bot, terminal chart, dan AI. Rasanya seperti aplikasi broker: gelap, padat, dan angka selalu paling mudah dibaca. Layar dirancang untuk mobile dulu, lalu desktop, lalu tablet.

## Prinsip

1. **Angka dulu.** Setiap layar menjawab saldo, PnL, dan posisi berjalan sebelum hal lain.
2. **Satu gradasi.** Gradasi hero hanya ada di `BalanceHero`, `ShareCard`, panel halaman masuk, dan ikon AI yang aktif. Semua kartu lain polos.
3. **Uang sungguhan selalu terlihat.** Tag Live tampil di profile, bot, posisi, dan tiket order.
4. **Bot selalu bernama.** Setiap posisi, trade, log, dan garis order di chart menyebut bot asalnya.
5. **Chart tetap bersih.** Blok SL, TP, dan garis pemicu hanya muncul saat ordernya ditekan. Label berada di ruang kosong kanan, tidak di atas candle. Level analisa yang berdekatan digabung.

## Warna

- Letakkan `surface-1` di atas `canvas`, lalu `surface-2` di dalam kartu. Pisahkan kartu dengan jarak dan beda warna, bukan garis atau bayangan.
- Tulis isi dengan `text` dan label dengan `text-muted`.
- Pakai `accent` untuk pilihan aktif dan satu tombol utama. Pasangkan dengan `on-accent`.
- Pakai `up` dan `down` hanya untuk untung, rugi, dan arah order. Selalu sertakan tanda + atau -, atau ikon arah.
- Di tiket order, isian berwarna hanya milik Buy (`up-fill`) dan Sell (`down-fill`). Jangan menaruh `accent` di sana.
- Emas menandai AI: `bot-ai` untuk rencana dan log, `hero-gold` di ujung gradasi.
- Warna bot (`bot-mm`, `bot-scalper`, `bot-runner`) hanya untuk identitas, tidak untuk status atau hasil.

Gradasi hero dibuat dari tiga token, dengan semua teks memakai `on-hero`:

```css
background:
  radial-gradient(95% 130% at 100% 100%, var(--hero-gold) 0%, transparent 62%),
  linear-gradient(140deg, var(--hero-teal) 0%, var(--hero-green) 68%);
```

## Tema

- **Gelap** adalah tema utama.
- **Terang** untuk pemakaian di bawah cahaya kuat.
- **Gelap, biru/merah** mengganti warna naik menjadi biru seperti Exness. Tema ini juga lebih mudah dibedakan oleh pengguna buta warna merah-hijau.

## Tipografi

- Satu keluarga huruf: Figtree. Hierarki datang dari ukuran dan ketebalan.
- Semua angka yang bisa berubah memakai gaya `num-*` dengan `font-variant-numeric: tabular-nums`, supaya kolom tidak bergeser.
- `num-hero` sekali per layar. Harga aktif memakai `num-xl`.
- Ukuran terkecil `caption` 12 px. `axis` 11 px khusus sumbu chart.
- Tulis judul dan label dengan huruf besar di awal saja, tanpa huruf kapital semua.

## Bentuk dan jarak

- Hero dan sheet memakai `radius-hero`, kartu `radius-xl`, baris di dalam kartu `radius-lg`, tombol dan tab `radius-pill`.
- Jarak antar kartu `space-2` di mobile dan `space-3` di desktop.
- Target sentuh minimal `touch` (44 px). Toolbar desktop dengan mouse boleh `control-dense` (36 px).
- `shadow-float` hanya untuk navigasi mengambang, menu, dan sheet.

## Gerak

- Transisi warna 160 ms. Tekan mengubah opacity, tidak mengubah ukuran.
- Jangan menganimasikan harga dan PnL. Angka berganti langsung.
- Hormati `prefers-reduced-motion`.

## Fokus dan aksesibilitas

- Ring fokus 2 px `accent` dengan jarak 2 px. Di atas hero, ring memakai `on-hero`.
- Teks minimal 4.5:1 di setiap tema. Batas kontrol memakai `line-strong`, minimal 3:1.
- Status bot selalu membawa ikon dan kata.
- Hitung mundur tidak diumumkan ke pembaca layar setiap detik.

## Bahasa

- Sapa pembaca dengan "Anda". Kalimat aktif dan pendek.
- Sebut angka, nama akun, dan jam WIB: "Bot mengecek ulang pukul 14:30 WIB."
- Pesan error menyebut penyebab dan cara memperbaikinya.
- Tombol memakai kata kerja yang menyebut hasilnya: "Tutup posisi", bukan "OK".
- Istilah trading tetap dalam bahasa aslinya: Buy, Sell, Stop Loss, Take Profit, Entry, Spread, Lot.
- Format angka Indonesia: `$12.568,58`, `+0,84%`. Jumlah desimal mengikuti instrumen.
- Tanpa emoji. Pakai tanda hubung biasa, titik, atau koma.

## Ikon dan logo

- Ikon dari Tabler (`@tabler/icons-react`), stroke 1,75. Satu keluarga untuk seluruh aplikasi.
- Logo utama adalah versi gelap, `nyxholm-gelap.svg`, untuk ikon aplikasi dan halaman masuk.
- Di dalam layar gelap pakai `nyxholm-tulisan-terang.svg` tanpa latar. Jangan menaruh logo di atas gradasi hero, kecuali di `ShareCard` dan halaman masuk, yang memakainya dengan warna `on-hero`.
- Kiri atas layar diisi `ProfileSwitcher`. Aplikasi ini tidak memakai avatar.

## Belum disinkronkan

- Warna, radius, dan tata letak Nyxholm lama sengaja tidak dibawa. UI ini dibuat baru.
- Chart produksi memakai `lightweight-charts`. `PriceChart` di sini rendisi SVG untuk mockup.
- Aplikasi ini hanya untuk trading cepat harian. Parameter bot, Backtrade Lab, jurnal riset, Router AI, hub MCP, notifikasi WhatsApp, editor strategi, dan form akun Exness tetap di Nyxholm lama.
