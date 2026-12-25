Panel lengkap satu bot, dibuka dari panah di `BotTile`.

- **MM Hunter, Hyper Scalper, Trend Runner:** saklar bot, jenis aktif (Shadow, Demo Sim, Live), saklar per instrumen, saklar AI Autopilot, hasil hari ini dan bulan ini, lalu Jeda dan Audit. Parameter risiko dan strategi tetap diatur di Nyxholm lama.
- **AI Autopilot:** saklar on/off, Entry Scan Interval (10 sampai 3600 detik), Active Position Guard (10 sampai 300 detik).
- Semua saklar langsung berlaku. Hanya interval AI yang memakai tombol simpan.
- Argumen kedua `onChange` menyebut field yang berubah. Bila `mode` berubah ke Live, atau bot bermode Live dinyalakan, buka `ConfirmSheet` dulu. Backend menolak mode live tanpa konfirmasi.
- Mode harus cocok dengan profile: Demo Sim untuk Demo Simulator, Live untuk akun Exness.
- Tampil sebagai sheet di mobile dan panel kanan di tablet. Di layar Bot pada desktop, keempat panel tampil berdampingan tanpa `onClose`.
