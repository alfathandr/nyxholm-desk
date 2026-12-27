import { UserJournalScreen } from "@/components/jurnal/user-journal";

export const metadata = { title: "Jurnal pengguna · Nyxholm Trading" };
export default async function Page({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <UserJournalScreen id={decodeURIComponent(id)} />;
}
