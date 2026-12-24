Tombol aksi berbentuk pil dengan tinggi minimal 44 px.

- `primary`: satu per area, untuk aksi utama di luar order.
- `buy` dan `sell`: hanya untuk mengirim order. Jangan memakai `primary` di tiket order.
- `danger`: tutup semua posisi, kill switch, konfirmasi live.
- `neutral` dan `ghost`: aksi pendamping.
- Label memakai kata kerja yang menyebut hasilnya: "Simpan pengaturan", "Tutup posisi".
- Isi `loading` selama request berjalan. Tombol terkunci agar order tidak terkirim dua kali.
