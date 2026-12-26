import { UserDeskScreen } from "@/components/akun/user-desk";

export const metadata = { title: "Akun pengguna · Nyxholm Trading" };
export default async function Page({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <UserDeskScreen id={decodeURIComponent(id)} />;
}
