import { Wordmark } from "@/components/ui";

/* Layar aplikasi dipasang mulai Fase 2 dan 3. */
export default function Home() {
  return (
    <main style={{ display: "grid", placeContent: "center", justifyItems: "center", gap: 16, minHeight: "100dvh" }}>
      <Wordmark width={120} />
      <h1 className="heading">Nyxholm Trading</h1>
    </main>
  );
}
