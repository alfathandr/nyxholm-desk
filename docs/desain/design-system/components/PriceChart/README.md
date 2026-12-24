Chart harga dengan order bernama, blok SL dan TP yang muncul saat ditekan, dan perbesaran.

**Order di chart**

- Setiap order tampil sebagai satu garis entry dengan nama pemiliknya: AI Autopilot, MM Hunter, Hyper Scalper, Trend Runner, atau Manual.
- Bawaannya hanya garis entry. Menekan garis, label, atau penandanya membuka fokus: blok TP, blok SL, dan garis pemicu BE, SL+, Trailing, Runner, serta TP sebagian. Tekan lagi, tekan area kosong, atau Escape untuk menutup.
- Hanya satu order yang terbuka dalam satu waktu. Order lain diredupkan.
- Blok SL memakai `chart-sl` saat masih rugi, `warn` saat di titik impas, dan `info` saat sudah mengunci untung (SL+).
- Titik yang sudah terlewati diberi centang. Tanda ≈ berarti perkiraan yang masih bergeser mengikuti ATR atau candle.
- Skala harga menyesuaikan agar semua titik order terlihat.

**Analisa otomatis**

- `vpvr`: volume per harga dari candle yang terlihat, 24 baris. Digambar di ruang kosong kanan, di belakang label. Baris di dalam value area 70% lebih terang.
- `levels`: POC, VAH, VAL, pPOC (kuning), EQH, EQL, PDH, PDL, High dan Low sesi Asia, London, NY (biru), pivot P, R1 sampai R3, S1 sampai S3, dan S/R (abu-abu).
- Level yang berdekatan digabung dalam satu label, misalnya "POC, London High +1". Tekan label untuk melihat semua nama dan harganya.
- Level di luar layar dikumpulkan di tepi atas atau bawah dengan panah.
- Level yang sudah tersapu (`swept`) dicoret dan diredupkan.
- `patterns`: lingkaran S untuk Sweep dan T untuk Tweezer, hijau untuk sinyal naik dan merah untuk sinyal turun.
- `zones`: FVG dan order block. `walls`: Whale Walls, khusus BTCUSD dan ETHUSD. `events`: rilis kalender ekonomi di sumbu waktu.
- Saat satu order dibuka, label analisa disembunyikan dan garisnya diredupkan.
- `smas`, `vwap`, `bands`, `emas` untuk garis. `rsi` dan `macd` membuka panel di bawah chart.

**Label tidak menutupi candle**

- Semua label berada di ruang kosong di kanan candle terakhir. Lebarnya mengikuti teks terpanjang, maksimal 40% chart. Di `lightweight-charts` pakai `rightOffset`.
- Label hanya berisi nama dan uang: "TP +$73,20", "MM +$41,50". Harganya cukup di sumbu kanan. Titik yang sudah terlewati hanya "✓ BE".
- Nama lengkap bot tampil di baris bawah chart. Rincian lengkap ada di `OrderLevels`.
- Tombol perbesaran berada di baris bawah chart, di luar grafik. `footer` mengisi sisi kirinya, misalnya dengan `ChartBotFilter`.

**Penanda**

- Bentuk mengikuti bot: AI panah, MM belah ketupat, Scalper bintang, Runner segi enam, Manual lingkaran. Isi penuh berarti entry, berongga berarti exit.
- Di samping penanda entry ada nama singkat: AI, MM, Scalper, Runner, Manual. Saat diperbesar, arah dan hasil exit ikut tampil. Saat satu order dibuka, teks penanda disembunyikan.

**Perbesaran**

- Geser untuk melihat ke belakang. Cubit atau tekan + dan - untuk memperbesar. Tombol tengah menampilkan grafik utuh.
- `wheelZoom` mengaktifkan roda mouse. Pakai di layar penuh dan terminal desktop.

**Lainnya**

- Rendisi SVG untuk mockup. Terminal memakai `lightweight-charts`, dengan data titik dari `exitPlan` dan `exitPlans` di backend Nyxholm.
- Bawaan mengikuti Nyxholm lama: EMA 20 dan 50, pivot, FVG, zona likuiditas, pola candle, Volume Profile, VPVR, Whale Walls, dan volume menyala. SMA, Bollinger, VWAP, RSI, dan MACD mati.
- `series` sama dengan `style`. Pakai `series` di Design canvas, karena di sana `style` berarti posisi elemen.
- `lines[].kind`: `entry`, `sl`, `tp`, `ai`, `pending`, `level`. Rencana AI selalu bergaris titik `bot-ai`.
- Tinggi minimal 320 px di mobile dan 480 px di desktop.
