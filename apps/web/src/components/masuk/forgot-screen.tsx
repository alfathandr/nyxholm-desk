"use client";

import { useState } from "react";
import { Button } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { authApi } from "@/lib/api/auth";
import { goodLength, RULE } from "@/lib/password";
import { login } from "@/lib/session";
import { Fields, Gate, Go, Links, useSend } from "./frame";
import styles from "./masuk.module.css";

/** Kode dari WhatsApp mengganti password, lalu langsung masuk dengan password baru. */
export function ForgotScreen() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const { send, wait, busy, alert } = useSend();
  const ask = async () => {
    if (await send(() => authApi.sendCode(email.trim()))) setSent(true);
  };
  const save = () =>
    send(async () => {
      await authApi.resetPassword(email.trim(), code.trim(), password);
      await login(email.trim(), password, true);
    });
  const ready = sent ? /^\d{6}$/.test(code.trim()) && goodLength(password) : !!email.trim();
  return (
    <Gate
      title="Lupa password"
      foot={
        <Links>
          <Go to="/login">Kembali ke halaman masuk</Go>
        </Links>
      }
    >
      <form
        className={styles["fields"]}
        method="post"
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) void (sent ? save() : ask());
        }}
      >
        <Fields>
          <TextField
            label="Email"
            type="email"
            name="email"
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            required
            disabled={sent}
            value={email}
            onChange={setEmail}
          />
          {sent ? (
            <>
              <p role="status" className="body nx-muted">
                Bila email ini terdaftar, kode 6 angka dikirim ke nomor WhatsApp akun tersebut. Kode berlaku 10 menit.
              </p>
              <TextField
                label="Kode dari WhatsApp"
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={6}
                value={code}
                onChange={setCode}
              />
              <TextField label="Password baru" hint={RULE} type="password" autoComplete="new-password" value={password} onChange={setPassword} />
            </>
          ) : (
            <p className="body nx-muted">Kode untuk mengganti password dikirim ke nomor WhatsApp akun Anda.</p>
          )}
          {alert}
          <Button type="submit" size="l" block loading={wait} disabled={!busy && !ready}>
            {sent ? "Simpan dan masuk" : "Kirim kode"}
          </Button>
          {sent ? (
            <Button variant="neutral" size="l" block disabled={wait} onClick={() => void ask()}>
              Kirim ulang kode
            </Button>
          ) : null}
        </Fields>
      </form>
    </Gate>
  );
}
