# Tata letak

Lima tujuan yang sama di semua ukuran: Beranda, Pasar, Terminal, Bot, AI. Yang berubah hanya susunan panelnya.

## Mobile, di bawah 768 px

| Layar | Susunan dari atas |
|---|---|
| Beranda | `BalanceHero`, posisi berjalan, 4 `BotTile` (2 kolom), instrumen |
| Pasar | Daftar `InstrumentRow`, `EventRow` |
| Terminal | Harga dan instrumen, `ChartToolbar`, chart, `AiHud`, tab Posisi / Order / Riwayat / Order book |
| Bot | `RiskGuard`, 4 `BotCard`, `BotSettings` sebagai sheet |
| AI | Tab Live Chat dan Decision Log, `ChatComposer` di bawah |

- Tepi layar `space-4`. `NavBar` mengambang di bawah.
- `AiDrawer` duduk tepat di atas `QuickOrder` di Terminal dan di layar penuh. Tarik ke atas untuk melihat alasan dan chat AI, terbaru di atas.
- `QuickOrder` menempel di atas `NavBar` pada Terminal. Tiket lengkap terbuka sebagai sheet.
- Chart punya mode layar penuh, contohnya `ChartFullscreen`. Saat layar diputar mendatar, chart otomatis layar penuh dan navigasi disembunyikan.
- `ChartBotFilter` tepat di bawah chart.

## Desktop, mulai 1200 px

| Kolom | Lebar | Isi |
|---|---|---|
| Kiri | `rail-width` | `NavBar` rail |
| Tengah | sisa ruang | `ChartToolbar`, chart dengan `DrawingTools` vertikal, lalu `PositionTable` |
| Kanan | `panel-width` | `QuickOrder` yang selalu ada, lalu tab AI (terbuka sejak awal, berisi `AiFeed`), Order, Rencana, Bot, dan Book untuk kripto |

- Bilah atas memuat `InstrumentTabs`, `ProfileSwitcher`, tombol berbagi, dan notifikasi.
- Tombol hentikan semua bot selalu ada di dasar rail kiri.
- Indikator, kalender, pengaturan chart, dan rencana order yang dipilih menggantikan isi panel kanan, supaya chart tidak pernah tertutup.
- Dialog tampil di tengah layar dan bisa ditutup dengan Esc.
- Layar penuh menyembunyikan rail, bilah atas, dan panel bawah. Panel AI tetap di samping chart dan bisa disembunyikan lewat tombol Panel AI.
- Mulai 1600 px, tambahkan kolom instrumen selebar 280 px di kiri chart.

## Tablet, 768 sampai 1199 px

- Rail di kiri memuat `NavBar`, berbagi, notifikasi, dan tombol hentikan semua bot. Bilah atas memuat `InstrumentTabs` dan `ProfileSwitcher`.
- **Potret:** chart selebar layar, lalu dua kolom di bawahnya. `AiFeed` di kiri selalu terlihat, `QuickOrder` dan tab Posisi, Order, Rencana, Bot di kanan. `InstrumentTabs` tanpa harga.
- **Lanskap:** chart di kiri, satu panel 344 px di kanan dengan `QuickOrder` dan tab AI, Posisi, Order, Rencana, Bot.
- Posisi memakai `PositionCard`, bukan tabel, supaya tombolnya cukup besar untuk jari. Riwayat ada di bawah posisi.
- `BotCard` dua kolom. `BotSettings` menetap di kanan saat lanskap, dan menjadi dialog saat potret.
- `AiFeed` memakai urutan terbaru di bawah, sama seperti desktop.

## Halaman publik

Dibuka dari tombol "Lihat sebagai tamu" di halaman masuk. Alurnya: pilih instrumen, lalu chart dengan AI di sampingnya.

| Boleh tampil | Tidak boleh tampil |
|---|---|
| Harga, chart, indikator, level analisa | Saldo, ekuitas, margin |
| Arah, lot, entry, SL, TP, untung rugi, nama bot | Nama profile, broker, leverage, mode Live atau Demo |
| Keputusan AI, alasannya, dan rencana | Chat pemilik, batas risiko harian, persen terhadap saldo |

- Posisi memakai `PositionCard` atau `PositionTable` dengan `readOnly` dan tanpa `mode`.
- `ChartToolbar` memakai `readOnly`. Tidak ada `QuickOrder`, `OrderTicket`, `BotSettings`, dan tombol berbagi.
- `AiFeed` tanpa `onToggle`, `onScan`, dan `commands`. Chat tamu dijawab agent terpisah yang tidak punya akses ke akun dan order.
- Penyaringan data dilakukan di backend, bukan disembunyikan di tampilan.
- Tampilkan kalimat bahwa analisa bukan saran investasi.
