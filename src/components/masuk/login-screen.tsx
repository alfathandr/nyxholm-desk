"use client";

import { browserSupportsWebAuthn } from "@simplewebauthn/browser";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Icon } from "@/components/ui";
import { BASE_PATH, NYXHOLM } from "@/lib/config";
import { loginWithPasskey, useSession } from "@/lib/session";
import { DeviceLogin } from "./device-login";
import { loginMessage, REFUSED } from "./login-message";
import { MarketHero } from "./market-hero";
import { isProblem, SessionProblem } from "./session-gate";
import styles from "./masuk.module.css";

export function LoginScreen() {
  const { phase, hasPasskey, refused } = useSession();
  const router = useRouter();
  const [keep, setKeep] = useState(true);
  const [other, setOther] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (phase === "authenticated") router.replace("/");
  }, [phase, router]);

  const enter = async () => {
    if (!browserSupportsWebAuthn()) return setError(loginMessage(null));
    setBusy(true);
    setError(null);
    try {
      await loginWithPasskey(keep);
    } catch (e) {
      /* Passkey terikat ke alamat Nyxholm. Selama browser belum mengizinkannya di sini, persetujuannya dilakukan di sana. */
      if (e instanceof Error && e.name === "SecurityError") setOther(true);
      else setError(loginMessage(e));
      setBusy(false);
    }
  };

  const wait = busy || phase !== "anonymous";
  const problem = isProblem(phase) ? phase : null;
  return (
    <div className={styles["page"]}>
      <MarketHero />
      <div className={styles["side"]}>
        <main className={styles["form"]}>
          {other && !problem ? (
            <DeviceLogin remember={keep} onBack={() => setOther(false)} />
          ) : (
            <>
              <h1 className="title">Masuk ke Nyxholm Trading</h1>
              {problem ? (
                <SessionProblem phase={problem} />
              ) : hasPasskey ? (
                <>
                  <button
                    type="button"
                    className="nx-btn nx-btn-primary nx-btn-l nx-block"
                    disabled={wait}
                    aria-busy={wait}
                    onClick={() => void enter()}
                  >
                    {wait ? <span className="nx-spin" aria-hidden /> : <Icon name="key" size={20} />}
                    <span>Masuk dengan passkey</span>
                  </button>
                  <button
                    type="button"
                    className="nx-btn nx-btn-neutral nx-btn-m nx-block"
                    disabled={wait}
                    onClick={() => {
                      setError(null);
                      setOther(true);
                    }}
                  >
                    <Icon name="qr" size={18} />
                    <span>Masuk dari perangkat lain</span>
                  </button>
                  {error || (refused && !wait) ? (
                    <p role="alert" className="label nx-down">
                      {error ?? REFUSED}
                    </p>
                  ) : null}
                  <label className="nx-ack">
                    <input type="checkbox" checked={keep} disabled={wait} onChange={() => setKeep((k) => !k)} />
                    <span>Ingat perangkat ini</span>
                  </label>
                </>
              ) : (
                <>
                  <p className="body">Belum ada passkey. Daftarkan dulu di Nyxholm, lalu kembali ke sini.</p>
                  {/* Bukan rute aplikasi ini, jadi bukan next/link. */}
                  <a className="nx-btn nx-btn-primary nx-btn-l nx-block" href={`${NYXHOLM}/onboarding`}>
                    <Icon name="key" size={20} />
                    <span>Buka Nyxholm</span>
                  </a>
                </>
              )}
              <div className={styles["line"]} />
              <a className="nx-btn nx-btn-neutral nx-btn-l nx-block" href={`${BASE_PATH}/tamu`}>
                <Icon name="eye" size={20} />
                <span>Lihat sebagai tamu</span>
              </a>
              <p className={`caption ${styles["note"]}`}>Pantau chart dan analisa AI tanpa akun.</p>
            </>
          )}
        </main>
      </div>
    </div>
  );
}
