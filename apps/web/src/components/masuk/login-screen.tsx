"use client";

import { useState } from "react";
import { Button, Icon } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { BASE_PATH } from "@/lib/config";
import { login } from "@/lib/session";
import { Gate, Go, Links, useSend } from "./frame";
import styles from "./masuk.module.css";

export function LoginScreen() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [keep, setKeep] = useState(true);
  const { send, wait, busy, alert } = useSend();
  return (
    <Gate
      title="Masuk ke Nyxholm Trading"
      foot={
        <>
          <Links>
            <Go to="/daftar">Buat akun</Go>
            <Go to="/lupa-password">Lupa password</Go>
          </Links>
          <div className={styles["line"]} />
          <a className="nx-btn nx-btn-neutral nx-btn-l nx-block" href={`${BASE_PATH}/tamu`}>
            <Icon name="eye" size={20} />
            <span>Lihat sebagai tamu</span>
          </a>
          <p className={`caption ${styles["note"]}`}>Pantau chart dan analisa AI tanpa akun.</p>
        </>
      }
    >
      <form
        className={styles["fields"]}
        /* Sebelum skrip siap, form tidak boleh menaruh password di alamat halaman. */
        method="post"
        onSubmit={(e) => {
          e.preventDefault();
          if (email.trim() && password) void send(() => login(email.trim(), password, keep));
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
        {alert}
        <Button type="submit" size="l" block loading={wait}>
          Masuk
        </Button>
      </form>
    </Gate>
  );
}
