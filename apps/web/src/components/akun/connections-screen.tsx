"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { Button, Switch } from "@/components/ui";
import { TextField } from "@/components/ui/field";
import { Load } from "@/components/layar/parts";
import { connectionReason, hermesApi, waApi, type HermesInput, type HermesProfile, type WaConnection, type WaSession } from "@/lib/api/connections";
import { ApiError } from "@/lib/api/http";
import { loginMessage } from "@/components/masuk/login-message";
import { Screen, useTask } from "./frame";
import { AdminOnly } from "./users-screen";

const WA = ["koneksi", "wa"];
const SESSIONS = [...WA, "sesi"];
const HERMES = ["koneksi", "hermes"];
const USED = [...HERMES, "dipakai"];

export const ConnectionsScreen = () => (
  <AdminOnly>
    <Screen title="Koneksi">
      <OpenWa />
      <Hermes />
    </Screen>
  </AdminOnly>
);

/** Alamat, kunci, dan izin jaringan privat, sama untuk kedua layanan. */
interface Address {
  url: string;
  apiKey: string;
  allowPrivate: boolean;
}
function AddressFields({ value: v, set, busy, kept }: { value: Address; set: (v: Address) => void; busy: boolean; kept: boolean }) {
  const rest = { autoComplete: "off", autoCapitalize: "none", spellCheck: false, disabled: busy } as const;
  return (
    <>
      <TextField label="Alamat" inputMode="url" placeholder="https://" {...rest} value={v.url} onChange={(url) => set({ ...v, url })} />
      <TextField
        label="API key"
        what="API key"
        type="password"
        hint={kept ? "Kosongkan untuk tetap memakai kunci yang tersimpan." : "Disimpan terenkripsi dan tidak bisa dilihat lagi."}
        {...rest}
        value={v.apiKey}
        onChange={(apiKey) => set({ ...v, apiKey })}
      />
      <Switch
        label="Jaringan privat"
        hint="Nyalakan bila layanan ini berjalan di server yang sama atau memakai http."
        checked={v.allowPrivate}
        disabled={busy}
        onChange={(allowPrivate) => set({ ...v, allowPrivate })}
      />
    </>
  );
}

function Pill({ on, children }: { on: boolean; children: ReactNode }) {
  return (
    <span className={`nx-pill ${on ? "nx-pill-up" : ""}`} style={{ flex: "none" }}>
      {children}
    </span>
  );
}

function OpenWa() {
  const q = useQuery({ queryKey: WA, queryFn: ({ signal }) => waApi.get(signal) });
  return (
    <section className="nx-card" aria-label="OpenWA">
      <div className="nx-row">
        <h2 className="heading nx-grow">OpenWA</h2>
        {q.data ? <Pill on={q.data.connected}>{q.data.connected ? "Tersambung" : "Belum disambungkan"}</Pill> : null}
      </div>
      <p className="body nx-muted">Mengirim notifikasi trading ke nomor WhatsApp setiap pengguna.</p>
      <Load name="OpenWA" as="lines" of={q}>
        {q.data ? <WaBody data={q.data} /> : null}
      </Load>
    </section>
  );
}

function WaBody({ data }: { data: WaConnection }) {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask(connectionReason);
  const [open, setOpen] = useState<"ubah" | "putus" | null>(null);
  const [v, set] = useState<Address>({ url: "", apiKey: "", allowPrivate: false });
  const after = () => client.invalidateQueries({ queryKey: WA });
  const edit = () => {
    set({ url: data.url ?? "", apiKey: "", allowPrivate: !!data.allowPrivate });
    setOpen("ubah");
  };
  if (!data.connected || open === "ubah")
    return (
      <form
        className="nx-form"
        aria-label="Sambungan OpenWA"
        onSubmit={(e) => {
          e.preventDefault();
          void run(() => waApi.save(v).then(after), "OpenWA tersambung.").then((ok) => ok && setOpen(null));
        }}
      >
        <AddressFields value={v} set={set} busy={busy} kept={false} />
        <Button type="submit" block loading={busy} disabled={off || !v.url.trim() || !v.apiKey.trim()}>
          Tes dan simpan
        </Button>
        {open === "ubah" ? (
          <Button variant="neutral" block onClick={() => setOpen(null)}>
            Batal
          </Button>
        ) : null}
        {note}
      </form>
    );
  return (
    <div className="nx-form">
      <p className="label ly-break">{data.url}</p>
      <Sessions chosen={data.session ?? ""} />
      {open === "putus" ? (
        <>
          <p className="body">Semua pengguna berhenti menerima notifikasi WhatsApp sampai OpenWA disambungkan lagi.</p>
          <Button
            variant="danger"
            block
            loading={busy}
            disabled={off}
            onClick={() => void run(() => waApi.remove().then(after), "OpenWA diputus.").then((ok) => ok && setOpen(null))}
          >
            Putuskan OpenWA
          </Button>
          <Button variant="neutral" block onClick={() => setOpen(null)}>
            Batal
          </Button>
        </>
      ) : (
        <>
          <div className="ly-two">
            <Button
              variant="neutral"
              loading={busy}
              disabled={off}
              onClick={() => void run(() => waApi.test().finally(() => client.invalidateQueries({ queryKey: SESSIONS })), "OpenWA menjawab, API key diterima.")}
            >
              Tes OpenWA
            </Button>
            <Button variant="neutral" disabled={off} onClick={edit}>
              Ubah alamat
            </Button>
          </div>
          <Button variant="neutral" block disabled={off} onClick={() => setOpen("putus")}>
            Putuskan
          </Button>
        </>
      )}
      {note}
    </div>
  );
}

const STATE: Record<WaSession["status"], string> = {
  connected: "Tersambung ke WhatsApp",
  connecting: "Sedang menyambung",
  qr: "Menunggu kode QR dipindai di OpenWA",
  stopped: "Berhenti",
  disconnected: "Terputus",
};
/** Satu sesi dipakai untuk mengirim ke semua pengguna. */
function Sessions({ chosen }: { chosen: string }) {
  const client = useQueryClient();
  const q = useQuery({ queryKey: SESSIONS, queryFn: ({ signal }) => waApi.sessions(signal) });
  const { run, off, note } = useTask(connectionReason);
  const list = q.data ?? [];
  return (
    <div role="group" aria-label="Sesi pengirim">
      <h3 className="label">Sesi pengirim</h3>
      {chosen ? null : <p className="caption nx-muted">Pilih satu sesi supaya notifikasi bisa dikirim.</p>}
      <Load name="Sesi OpenWA" as="lines" of={q}>
        {list.map((s) => (
          <div key={s.id} className="ly-row nx-row" role="group" aria-label={s.name}>
            <div className="nx-grow" style={{ display: "grid", gap: 2, minWidth: 0 }}>
              <span className="label ly-break">{s.name}</span>
              <span className={`caption ${s.status === "connected" ? "nx-muted" : "nx-down"}`}>
                {s.phone ? `+${s.phone.replace(/\D/g, "")} · ` : ""}
                {STATE[s.status]}
              </span>
            </div>
            {s.id === chosen ? (
              <Pill on>Dipakai</Pill>
            ) : (
              <Button
                variant="neutral"
                aria-label={`Pakai sesi ${s.name}`}
                disabled={off}
                onClick={() => void run(() => waApi.use(s.id).then((r) => client.setQueryData(WA, r)), `Notifikasi dikirim dari ${s.name}.`)}
              >
                Pakai
              </Button>
            )}
          </div>
        ))}
        {list.length ? null : <p className="caption nx-muted">Belum ada sesi. Buat sesi dan pindai kode QR di OpenWA.</p>}
      </Load>
      {note}
    </div>
  );
}

function Hermes() {
  const list = useQuery({ queryKey: HERMES, queryFn: ({ signal }) => hermesApi.list(signal) });
  const used = useQuery({ queryKey: USED, queryFn: ({ signal }) => hermesApi.ai(signal) });
  const profiles = list.data ?? [];
  const id = used.data ? used.data.config.hermesProfileId || profiles.find((p) => p.isDefault)?.id : undefined;
  return (
    <>
      <section className="nx-card" aria-label="Hermes">
        <h2 className="heading">Hermes</h2>
        <p className="body nx-muted">Dipakai AI Autopilot dan chat AI. Hanya akun admin yang memakainya.</p>
        <Load name="Hermes" as="lines" of={list}>
          {profiles.map((p) => (
            <Profile key={p.id} profile={p} used={p.id === id} />
          ))}
          {profiles.length ? null : <p className="caption nx-muted">Belum ada profil. AI Autopilot dan chat AI belum bisa dipakai.</p>}
        </Load>
      </section>
      {list.data ? <AddProfile first={!profiles.length} /> : null}
    </>
  );
}

const BLANK: HermesInput = { name: "", slug: "", baseUrl: "", apiKey: "", allowPrivate: false, defaultModel: "" };
function ProfileFields({ value: v, set, busy, kept, models }: { value: HermesInput; set: (v: HermesInput) => void; busy: boolean; kept: boolean; models: string[] }) {
  const rest = { autoComplete: "off", autoCapitalize: "none", spellCheck: false, disabled: busy } as const;
  return (
    <>
      <TextField label="Nama" autoComplete="off" value={v.name} onChange={(name) => set({ ...v, name })} disabled={busy} maxLength={80} />
      <AddressFields
        value={{ url: v.baseUrl, apiKey: v.apiKey, allowPrivate: v.allowPrivate }}
        set={(a) => set({ ...v, baseUrl: a.url, apiKey: a.apiKey, allowPrivate: a.allowPrivate })}
        busy={busy}
        kept={kept}
      />
      <TextField
        label="Profil"
        hint="Nama profil di server Hermes. Kosongkan untuk profil bawaan."
        {...rest}
        value={v.slug}
        onChange={(slug) => set({ ...v, slug })}
        maxLength={64}
      />
      <TextField
        label="Model"
        hint={models.length ? `Tersedia: ${models.join(", ")}.` : "Kosongkan untuk model bawaan Hermes."}
        {...rest}
        value={v.defaultModel}
        onChange={(defaultModel) => set({ ...v, defaultModel })}
        maxLength={160}
      />
    </>
  );
}

function Profile({ profile: p, used }: { profile: HermesProfile; used: boolean }) {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask(connectionReason);
  const [open, setOpen] = useState<"ubah" | "hapus" | null>(null);
  const [v, set] = useState<HermesInput>(BLANK);
  const [models, setModels] = useState<string[]>([]);
  const after = () => client.invalidateQueries({ queryKey: HERMES });
  const test = () => hermesApi.test(p.id).then((r) => setModels(r.models ?? []));
  const saveAndTest = async () => {
    await hermesApi.update(p, v).finally(after);
    await test().catch((e: unknown) => {
      throw new ApiError(`Perubahan tersimpan, tetapi tesnya gagal. ${connectionReason(e) ?? loginMessage(e)}`, 422);
    });
  };
  const act = (task: () => Promise<unknown>, done: string) => void run(task, done).then((ok) => ok && setOpen(null));
  return (
    <div className="ly-row nx-form" role="group" aria-label={p.name}>
      <div className="nx-row">
        <div className="nx-grow" style={{ display: "grid", gap: 2, minWidth: 0 }}>
          <span className="label ly-break">{p.name}</span>
          <span className="caption nx-muted ly-break">{p.baseUrl}</span>
          <span className="caption nx-muted ly-break">
            {[p.slug && `Profil ${p.slug}`, p.defaultModel ? `Model ${p.defaultModel}` : "Model bawaan"].filter(Boolean).join(" · ")}
          </span>
        </div>
        {used ? <Pill on>Dipakai</Pill> : null}
      </div>
      {open === "ubah" ? (
        <form
          className="nx-form"
          aria-label={`Ubah ${p.name}`}
          onSubmit={(e) => {
            e.preventDefault();
            act(saveAndTest, "Tersimpan, Hermes menjawab.");
          }}
        >
          <ProfileFields value={v} set={set} busy={busy} kept models={models} />
          <Button type="submit" block loading={busy} disabled={off || !v.name.trim() || !v.baseUrl.trim()}>
            Simpan dan tes
          </Button>
          <Button variant="neutral" block onClick={() => setOpen(null)}>
            Batal
          </Button>
        </form>
      ) : open === "hapus" ? (
        <>
          <p className="body">
            {used ? "AI Autopilot dan chat AI berpindah ke profil lain, atau berhenti bila tidak ada lagi." : "Profil ini tidak sedang dipakai."}
          </p>
          <Button variant="danger" block loading={busy} disabled={off} onClick={() => act(() => hermesApi.remove(p.id).finally(after), "Profil dihapus.")}>
            Hapus {p.name}
          </Button>
          <Button variant="neutral" block onClick={() => setOpen(null)}>
            Batal
          </Button>
        </>
      ) : (
        <div className="ly-two">
          {used ? null : (
            <Button
              disabled={off}
              onClick={() => act(() => hermesApi.use(p.id).then((r) => client.setQueryData(USED, r)), `AI sekarang memakai ${p.name}.`)}
            >
              Pakai
            </Button>
          )}
          <Button variant="neutral" loading={busy} disabled={off} onClick={() => act(test, "Hermes menjawab, API key diterima.")}>
            Tes Hermes
          </Button>
          <Button
            variant="neutral"
            disabled={off}
            onClick={() => {
              set({ name: p.name, slug: p.slug, baseUrl: p.baseUrl, apiKey: "", allowPrivate: p.allowPrivate, defaultModel: p.defaultModel });
              setOpen("ubah");
            }}
          >
            Ubah
          </Button>
          <Button variant="neutral" disabled={off} onClick={() => setOpen("hapus")}>
            Hapus
          </Button>
        </div>
      )}
      {note}
    </div>
  );
}

function AddProfile({ first }: { first: boolean }) {
  const client = useQueryClient();
  const { run, busy, off, note } = useTask(connectionReason);
  const [open, setOpen] = useState(first);
  const [v, set] = useState(BLANK);
  const [models, setModels] = useState<string[]>([]);
  if (!open && !first)
    return (
      <Button variant="neutral" icon="plus" block onClick={() => setOpen(true)}>
        Tambah profil Hermes
      </Button>
    );
  const ready = !!v.name.trim() && !!v.baseUrl.trim() && !!v.apiKey.trim();
  const save = async () => {
    /* Yang tidak menjawab tidak disimpan. */
    setModels((await hermesApi.try(v)).models ?? []);
    await hermesApi.create(v);
    set(BLANK);
    await client.invalidateQueries({ queryKey: HERMES });
  };
  return (
    <form
      className="nx-card"
      aria-label="Tambah profil Hermes"
      onSubmit={(e) => {
        e.preventDefault();
        void run(save, "Profil tersimpan, Hermes menjawab.");
      }}
    >
      <h2 className="heading">{first ? "Hubungkan Hermes" : "Tambah profil Hermes"}</h2>
      <ProfileFields value={v} set={set} busy={busy} kept={false} models={models} />
      <Button type="submit" block loading={busy} disabled={off || !ready}>
        Tes dan simpan
      </Button>
      {note}
    </form>
  );
}
