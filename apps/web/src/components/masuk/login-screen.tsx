"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Button, Icon } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { BASE_PATH } from "@/lib/config";
import { login, useSession } from "@/lib/session";
import { loginMessage, REFUSED } from "./login-message";
import { MarketHero } from "./market-hero";
import { SessionProblem } from "./session-gate";
import styles from "./masuk.module.css";

export function LoginScreen() {
  const { phase, refused } = useSession();
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [keep, setKeep] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (phase === "authenticated") router.replace("/");
  }, [phase, router]);

  const enter = async () => {
    setBusy(true);
    setError(null);
    try {
      await login(email.trim(), password, keep);
    } catch (e) {
      setError(loginMessage(e));
      setBusy(false);
    }
  };

  const wait = busy || phase !== "anonymous";
  return (
    <div className={styles["page"]}>
      <MarketHero />
      <div className={styles["side"]}>
        <main className={styles["form"]}>
          <h1 className="title">Masuk ke Nyxholm Trading</h1>
          {phase === "unreachable" ? (
            <SessionProblem />
          ) : (
            <form
              className={styles["fields"]}
              /* Sebelum skrip siap, form tidak boleh menaruh password di alamat halaman. */
              method="post"
              onSubmit={(e) => {
                e.preventDefault();
                if (!wait && email.trim() && password) void enter();
              }}
            >
              <TextField
                label="Email"
                type="email"
                name="email"
                autoComplete="username"
                autoCapitalize="none"
                spellCheck={false}
                required
                value={email}
                onChange={setEmail}
              />
              <TextField
                label="Password"
                type="password"
                name="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={setPassword}
              />
              <label className="nx-ack">
                <input type="checkbox" checked={keep} disabled={busy} onChange={() => setKeep((k) => !k)} />
                <span>Ingat perangkat ini</span>
              </label>
              {error || (refused && !wait) ? (
                <p role="alert" className="label nx-down">
                  {error ?? REFUSED}
                </p>
              ) : null}
              <Button type="submit" size="l" block loading={wait}>
                Masuk
              </Button>
            </form>
          )}
          <div className={styles["line"]} />
          <a className="nx-btn nx-btn-neutral nx-btn-l nx-block" href={`${BASE_PATH}/tamu`}>
            <Icon name="eye" size={20} />
            <span>Lihat sebagai tamu</span>
          </a>
          <p className={`caption ${styles["note"]}`}>Pantau chart dan analisa AI tanpa akun.</p>
        </main>
      </div>
    </div>
  );
}
