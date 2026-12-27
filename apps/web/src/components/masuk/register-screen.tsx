"use client";

import { useState } from "react";
import { Button } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { goodLength, RULE } from "@/lib/password";
import { register } from "@/lib/session";
import { Fields, Gate, Go, Links, useSend } from "./frame";
import styles from "./masuk.module.css";

export function RegisterScreen() {
  const [v, set] = useState({ name: "", email: "", phone: "", password: "" });
  const { send, wait, busy, alert } = useSend();
  const ready = !!v.name.trim() && !!v.email.trim() && !!v.phone.trim() && goodLength(v.password);
  return (
    <Gate
      title="Buat akun"
      foot={
        <Links>
          <Go to="/login">Sudah punya akun</Go>
        </Links>
      }
    >
      <form
        className={styles["fields"]}
        method="post"
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) void send(() => register({ ...v, name: v.name.trim(), email: v.email.trim(), phone: v.phone.trim() }));
        }}
      >
        <Fields>
          <TextField label="Nama" name="name" autoComplete="name" required maxLength={80} value={v.name} onChange={(name) => set({ ...v, name })} />
          <TextField
            label="Email"
            type="email"
            name="email"
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            required
            value={v.email}
            onChange={(email) => set({ ...v, email })}
          />
          <TextField
            label="Nomor WhatsApp"
            hint="Untuk menerima kode saat mengganti password. Contoh: 0812 3456 7890."
            type="tel"
            name="phone"
            autoComplete="tel"
            required
            maxLength={30}
            value={v.phone}
            onChange={(phone) => set({ ...v, phone })}
          />
          <TextField
            label="Password"
            hint={RULE}
            type="password"
            name="password"
            autoComplete="new-password"
            required
            value={v.password}
            onChange={(password) => set({ ...v, password })}
          />
          {alert}
          <Button type="submit" size="l" block loading={wait} disabled={!busy && !ready}>
            Daftar
          </Button>
        </Fields>
      </form>
    </Gate>
  );
}
