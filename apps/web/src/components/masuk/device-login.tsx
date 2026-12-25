"use client";

import { useEffect, useState } from "react";
import { Button, Icon } from "@/components/ui";
import { approveUrl, authApi, type DeviceRequest } from "@/lib/api/auth";
import { pollDevice } from "@/lib/session";
import { loginMessage } from "./login-message";
import styles from "./masuk.module.css";

const POLL = 1500;

/** Kode QR menjadi satu path SVG, tanpa gambar data URL. */
async function qrPath(text: string): Promise<{ d: string; size: number }> {
  const { create } = await import("qrcode");
  const { modules } = create(text, { errorCorrectionLevel: "M" });
  let d = "";
  for (let y = 0; y < modules.size; y++) for (let x = 0; x < modules.size; x++) if (modules.get(y, x)) d += `M${x} ${y}h1v1h-1z`;
  return { d, size: modules.size };
}

export function DeviceLogin({ remember, onBack }: { remember: boolean; onBack: () => void }) {
  const [round, setRound] = useState(0);
  const [shown, setShown] = useState<{ device: DeviceRequest; qr: { d: string; size: number } } | null>(null);
  const [left, setLeft] = useState(0);
  const [ended, setEnded] = useState<string | null>(null);

  useEffect(() => {
    let stopped = false;
    let device: DeviceRequest | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let clock: ReturnType<typeof setInterval> | undefined;
    const cancel = () => {
      if (device) void authApi.deviceCancel(device).catch(() => undefined);
      device = null;
    };
    const end = (text: string) => {
      clearTimeout(timer);
      clearInterval(clock);
      device = null;
      setShown(null);
      setEnded(text);
    };
    const poll = async () => {
      if (!device) return;
      try {
        const status = await pollDevice(device);
        if (status === "approved") return void (device = null);
        if (stopped) return;
        if (status === "expired") return end("Kode sudah kedaluwarsa.");
        if (status === "rejected") return end("Permintaan ditolak dari perangkat lain.");
      } catch {
        /* Gangguan sesaat. Kode tetap berlaku sampai waktunya habis. */
      }
      if (!stopped && device) timer = setTimeout(() => void poll(), POLL);
    };
    void (async () => {
      try {
        const d = await authApi.deviceStart(remember);
        device = d;
        const qr = await qrPath(approveUrl(d.approveKey));
        if (stopped) return cancel();
        const tick = () => {
          const s = Math.ceil((Date.parse(d.expiresAt) - Date.now()) / 1000);
          setLeft(Math.max(s, 0));
          if (s <= 0) end("Kode sudah kedaluwarsa.");
        };
        setShown({ device: d, qr });
        clock = setInterval(tick, 1000);
        timer = setTimeout(() => void poll(), POLL);
        tick();
      } catch (e) {
        if (!stopped) end(loginMessage(e));
      }
    })();
    return () => {
      stopped = true;
      clearTimeout(timer);
      clearInterval(clock);
      cancel();
    };
  }, [remember, round]);

  return (
    <>
      <h1 className="title">Masuk dari perangkat lain</h1>
      {ended ? (
        <>
          <p role="alert" className="label nx-warn">
            {ended}
          </p>
          <Button
            variant="neutral"
            block
            onClick={() => {
              setEnded(null);
              setRound((r) => r + 1);
            }}
          >
            Buat kode baru
          </Button>
        </>
      ) : (
        <>
          <p className="body">
            Setujui dengan passkey di Nyxholm, di perangkat ini atau dengan memindai kode QR. Pastikan kodenya sama.
          </p>
          <div className={styles["qr"]} aria-busy={!shown}>
            <svg viewBox={`0 0 ${shown?.qr.size ?? 1} ${shown?.qr.size ?? 1}`} role="img" aria-label="Kode QR untuk masuk">
              <path d={shown?.qr.d ?? ""} fill="#000" shapeRendering="crispEdges" />
            </svg>
          </div>
          <p className={`title nx-num ${styles["code"]}`}>{shown?.device.userCode ?? "-"}</p>
          <p className={`caption ${styles["note"]}`}>
            {shown
              ? `Tanpa kamera: buka ${approveUrl().replace(/^https?:\/\//, "")} lalu ketik kodenya. Berlaku ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}.`
              : "Menyiapkan kode"}
          </p>
          {shown ? (
            /* Tab ini tetap terbuka dan masuk sendiri setelah disetujui. */
            <a
              className="nx-btn nx-btn-primary nx-btn-l nx-block"
              href={approveUrl(shown.device.approveKey)}
              target="_blank"
              rel="noopener noreferrer"
            >
              <Icon name="key" size={20} />
              <span>Setujui di perangkat ini</span>
            </a>
          ) : null}
        </>
      )}
      <Button variant="neutral" block onClick={onBack}>
        Kembali
      </Button>
    </>
  );
}
