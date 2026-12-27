"use client";

import { useQuery } from "@tanstack/react-query";
import { AdminOnly, KEY } from "@/components/akun/users-screen";
import { usersApi } from "@/lib/api/auth";
import { JournalScreen } from "./journal";

/** Jurnal pengguna lain. Server hanya menjawab admin, dan tidak punya rute untuk mengubahnya. */
export const UserJournalScreen = ({ id }: { id: string }) => (
  <AdminOnly>
    <Named id={id} />
  </AdminOnly>
);
function Named({ id }: { id: string }) {
  const people = useQuery({ queryKey: KEY, queryFn: ({ signal }) => usersApi.list(signal) });
  return <JournalScreen user={{ id, name: people.data?.find((u) => u.id === id)?.name ?? "pengguna" }} />;
}
