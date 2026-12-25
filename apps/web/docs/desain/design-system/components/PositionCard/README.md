Posisi berjalan untuk mobile dan tablet, dengan letak harga di antara SL dan TP.

- Titik menunjukkan harga sekarang, garis tegak menunjukkan entry.
- `progress` dan `entryAt` memakai skala 0 (SL) sampai 100 (TP). Untuk Sell, balikkan hitungannya agar TP tetap di kanan.
- `slLabel` diganti "SL+" bila stop sudah di zona untung, atau "BE" bila sama dengan entry.
- `readOnly` menyembunyikan aksi di halaman publik.
- "Tutup" membuka `ConfirmSheet` untuk posisi live.
- Isi `onShare` untuk menampilkan tombol berbagi yang membuka `ShareSheet`.
