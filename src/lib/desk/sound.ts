/** Tiga suara notifikasi, dibuat langsung di browser. Tidak ada berkas suara yang diunduh. */
export type Tone = "open" | "loss" | "profit";
export const TONES: { id: Tone; label: string; hint: string }[] = [
  { id: "open", label: "Open Order", hint: "Pola terkonfirmasi, order terisi" },
  { id: "loss", label: "Loss", hint: "Setup batal, kena SL, tidak berlaku lagi" },
  { id: "profit", label: "Take Profit", hint: "BE, SL+, TP" },
];
/** Nada: frekuensi (Hz), mulai, lama (detik), dan volume. */
type Note = [hz: number, at: number, long: number, gain: number];
const NOTES: Record<Tone, { wave: OscillatorType; notes: Note[] }> = {
  open: {
    wave: "triangle",
    notes: [
      [659.25, 0, 0.16, 0.5],
      [987.77, 0.13, 0.34, 0.5],
    ],
  },
  loss: {
    wave: "triangle",
    notes: [
      [392, 0, 0.24, 0.6],
      [261.63, 0.2, 0.5, 0.6],
    ],
  },
  profit: {
    wave: "sine",
    notes: [
      [1046.5, 0, 0.2, 0.4],
      [1318.51, 0.1, 0.22, 0.4],
      [1567.98, 0.2, 0.7, 0.45],
      [3135.96, 0.2, 0.4, 0.1],
    ],
  },
};
export function schedule(ctx: BaseAudioContext, tone: Tone, from = ctx.currentTime): void {
  const { wave, notes } = NOTES[tone];
  for (const [hz, at, long, gain] of notes) {
    const [osc, vol] = [ctx.createOscillator(), ctx.createGain()];
    const t = from + 0.02 + at;
    osc.type = wave;
    osc.frequency.value = hz;
    vol.gain.setValueAtTime(0, t);
    vol.gain.linearRampToValueAtTime(gain, t + 0.012);
    vol.gain.exponentialRampToValueAtTime(0.001, t + long);
    osc.connect(vol).connect(ctx.destination);
    osc.start(t);
    osc.stop(t + long + 0.02);
  }
}

let ctx: AudioContext | null = null;
/** Browser baru mengizinkan suara setelah halaman disentuh, jadi ini dipanggil dari sentuhan. */
export function unlock(): void {
  try {
    ctx ??= new AudioContext();
    if (ctx.state !== "running") void ctx.resume().catch(() => {});
  } catch {
    /* Perangkat tanpa suara: notifikasi tertulis tetap tampil. */
  }
}
/** Suara yang belum diizinkan dibuang, bukan ditunda, supaya tidak berbunyi terlambat. */
export function play(tone: Tone): void {
  if (ctx?.state === "running") schedule(ctx, tone);
}
/** Dari tombol coba, jadi boleh menunggu izinnya. */
export function preview(tone: Tone): void {
  unlock();
  void ctx?.resume().then(
    () => play(tone),
    () => {},
  );
}
