import type { Metadata } from "next";
import { LoginScreen } from "@/components/masuk/login-screen";

export const metadata: Metadata = { title: "Masuk | Nyxholm Trading" };

export default function Page() {
  return <LoginScreen />;
}
