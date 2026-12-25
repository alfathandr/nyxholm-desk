import { redirect } from "next/navigation";
import { GuestChart } from "@/components/tamu/chart";
import { SYMBOLS } from "@/lib/desk/base";

export default async function Page({ params }: { params: Promise<{ symbol: string }> }) {
  const { symbol } = await params;
  const start = SYMBOLS.find((s) => s.toLowerCase() === symbol.toLowerCase());
  if (!start) redirect("/tamu");
  return <GuestChart start={start} />;
}
