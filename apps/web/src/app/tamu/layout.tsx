import type { Metadata } from "next";
import type { ReactNode } from "react";
import { GuestData } from "@/components/tamu/data";
import "@/styles/layar.css";
import icon from "../../../public/icon-192.png";

export const metadata: Metadata = {
  title: "Mode tamu | Nyxholm Trading",
  /* Dari berkas statis build, supaya halaman tamu tidak bergantung pada berkas milik aplikasi utama. */
  icons: { icon: icon.src },
};

/** Di luar grup (pemilik): tanpa sesi, token, dan service worker. */
export default function Layout({ children }: { children: ReactNode }) {
  return <GuestData>{children}</GuestData>;
}
