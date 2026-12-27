"use client";

import { useRef, useState } from "react";
import { Button, Icon } from "@/components/ui";
import { botOf } from "@/components/ui/bot-id";
import { TextArea } from "@/components/ui/field";
import { botsApi } from "@/lib/api/bots";
import { ApiError } from "@/lib/api/http";
import type { BotDefinition, CustomBot, CustomCheck, PythonBotId } from "@/lib/api/types/bots";
import { useBusy } from "@/lib/desk/act";
import { useAccounts, useBotGuide, useBots, useCustomBots } from "@/lib/desk/data";
import { isDemo } from "@/lib/desk/base";
import { copyText, fileName, saveFile } from "@/lib/desk/files";
import { explain } from "@/lib/desk/reasons";
import { useLock } from "@/lib/desk/views";
import { useMayImport } from "@/lib/session";
import { slots, useActions } from "./actions";
import { CardHead, Load } from "./parts";
import { useUi } from "./ui-state";

const pretty = (d: BotDefinition) => JSON.stringify(d, null, 2);
/** Sama dengan batas server. */
const MAX_TEXT = 32_000;

export const Rules = ({ list }: { list: string[] }) => (
  <ul className="nx-rules body">
    {list.map((r) => (
      <li key={r}>{r}</li>
    ))}
  </ul>
);

function CopyGuide() {
  const guide = useBotGuide(true);
  const { say } = useUi();
  const text = guide.data?.text;
  return (
    <div className="ly-two">
      <Button
        variant="neutral"
        disabled={!text}
        onClick={() =>
          void copyText(text!).then((ok) =>
            say(ok ? "Panduan disalin. Tempel ke AI, lalu jelaskan strategi yang Anda mau." : "Browser menolak menyalin. Pakai Unduh panduan.", true),
          )
        }
      >
        Salin panduan untuk AI
      </Button>
      <Button variant="neutral" disabled={!text} onClick={() => saveFile("panduan-bot-nyxholm.md", text!, "text/markdown")}>
        Unduh panduan
      </Button>
      {guide.isError ? <p className="caption nx-down">Panduan belum bisa dimuat. {explain(guide.error)}</p> : null}
    </div>
  );
}

/** Bot buatan pengguna sendiri. Hanya tampil bila admin mengizinkannya, dan server juga memeriksanya. */
export function CustomCard() {
  const may = useMayImport();
  const list = useCustomBots(may);
  const { open } = useUi();
  if (!may) return null;
  const d = list.data;
  const full = !!d && d.items.length >= d.maxBots;
  return (
    <section className="nx-card" aria-label="Bot buatan sendiri">
      <header className="nx-cardhead">
        <h3 className="heading">Bot buatan sendiri</h3>
        {d ? (
          <span className="caption nx-muted nx-num">
            {d.items.length} dari {d.maxBots} tersimpan, {d.activeCount} dari {d.maxActive} aktif
          </span>
        ) : null}
      </header>
      <p className="caption nx-muted">
        Minta AI menulis aturannya, lalu impor JSON-nya ke sini. Hanya Anda dan admin yang bisa melihat bot ini.
      </p>
      <Load name="Bot buatan sendiri" as="lines" of={list}>
        {d?.items.map((b) => (
          <button key={b.botId} type="button" className="ly-row nx-rowbtn" onClick={() => open({ kind: "rules", bot: b.botId })}>
            <span className="label nx-grow ly-break">{b.botName}</span>
            <span className="caption nx-muted">{b.usable ? "Lihat aturan" : "Tidak bisa dipakai"}</span>
            <Icon name="right" size={16} />
          </button>
        ))}
      </Load>
      <CopyGuide />
      <Button block icon="plus" disabled={!d || full} onClick={() => open({ kind: "import" })}>
        Impor bot JSON
      </Button>
      {full ? <p className="caption nx-muted">Sudah {d.maxBots} bot. Hapus salah satu untuk menambah yang baru.</p> : null}
    </section>
  );
}

type Verdict = { ok: true; found: CustomCheck } | { ok: false; errors: string[]; fix?: string };
const refusal = (e: unknown): Verdict =>
  e instanceof ApiError && e.details.length
    ? { ok: false, errors: e.details, ...(e.fixText ? { fix: e.fixText } : {}) }
    : { ok: false, errors: [explain(e)] };

/** Tempel atau pilih berkas, periksa, baca aturannya dalam bahasa biasa, baru simpan. */
export function ImportBot({ bot }: { bot?: PythonBotId | undefined }) {
  const { close, open, say } = useUi();
  const act = useActions();
  const lock = useLock();
  const guide = useBotGuide(true);
  const demo = isDemo(useAccounts().data);
  const saving = useBusy().has(slots.imports);
  const [text, setText] = useState("");
  const [checking, setChecking] = useState(false);
  const [verdict, setVerdict] = useState<Verdict | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const busy = saving || checking;
  const change = (t: string) => {
    setText(t);
    setVerdict(null);
  };
  const check = async () => {
    if (text.length > MAX_TEXT) return setVerdict({ ok: false, errors: ["Isinya terlalu panjang. Maksimal 32.000 huruf."] });
    setChecking(true);
    try {
      setVerdict({ ok: true, found: await botsApi.checkCustom(text, bot) });
    } catch (e) {
      setVerdict(refusal(e));
    } finally {
      setChecking(false);
    }
  };
  const save = async () => {
    const id = await act.importBot(text, bot, (e) => setVerdict(refusal(e)));
    if (id) open({ kind: "risk", bot: id });
  };
  return (
    <section className="nx-card">
      <CardHead title={bot ? `Ganti aturan ${botOf(bot).name}` : "Impor bot JSON"} close={close} label="Tutup panel" />
      <ol className="nx-rules body">
        <li>Salin panduan, tempel ke AI pilihan Anda, lalu jelaskan strategi yang Anda mau.</li>
        <li>Salin JSON dari jawaban AI ke kolom di bawah, lalu tekan Periksa.</li>
        <li>Bila ada yang salah, salin pesannya kembali ke AI.</li>
      </ol>
      <CopyGuide />
      <TextArea label="JSON bot" value={text} onChange={change} disabled={busy} rows={8} placeholder='{ "versi": 1, "nama": "..." }' />
      <input
        ref={file}
        type="file"
        hidden
        aria-label="Berkas JSON"
        accept=".json,.txt,application/json,text/plain"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = "";
          if (f) void f.text().then(change, () => say("Berkas ini tidak bisa dibaca."));
        }}
      />
      <div className="nx-chips">
        <Button variant="neutral" size="s" disabled={busy} onClick={() => file.current?.click()}>
          Pilih berkas
        </Button>
        {guide.data?.examples.map((x) => (
          <Button key={String(x["nama"])} variant="neutral" size="s" disabled={busy} onClick={() => change(pretty(x))}>
            Contoh {String(x["nama"])}
          </Button>
        ))}
      </div>
      {verdict?.ok === false ? (
        <div role="alert" className="nx-form">
          <p className="label nx-down">Belum bisa dipakai. Yang perlu diperbaiki:</p>
          <Rules list={verdict.errors} />
          {verdict.fix ? (
            <Button
              variant="neutral"
              block
              onClick={() => void copyText(verdict.fix!).then((ok) => say(ok ? "Pesan disalin. Kirim ke AI yang membuat JSON ini." : "Browser menolak menyalin.", true))}
            >
              Salin pesan untuk AI
            </Button>
          ) : null}
        </div>
      ) : null}
      {verdict?.ok ? (
        <div role="status" className="nx-form">
          <h3 className="heading ly-break">{verdict.found.name}</h3>
          {verdict.found.note ? <p className="caption nx-muted ly-break">{verdict.found.note}</p> : null}
          <Rules list={verdict.found.summary} />
          <p className="nx-note nx-note-warn">
            <Icon name="warning" size={18} />
            <span>
              Pastikan aturan di atas sesuai keinginan Anda. Aplikasi hanya memeriksa formatnya, bukan untung ruginya.
              {demo ? "" : " Akun Anda Real, jadi lebih aman mencobanya di akun demo dulu."}
            </span>
          </p>
        </div>
      ) : null}
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      {verdict?.ok ? (
        <Button block loading={saving} disabled={!!lock || busy} onClick={() => void save()}>
          {bot ? "Ganti aturan" : "Simpan bot"}
        </Button>
      ) : (
        <Button block loading={checking} disabled={!!lock || busy || !text.trim()} onClick={() => void check()}>
          Periksa
        </Button>
      )}
    </section>
  );
}

export function BotRules({ bot }: { bot: PythonBotId }) {
  const list = useCustomBots(true);
  const { close } = useUi();
  const b = list.data?.items.find((x) => x.botId === bot);
  return (
    <section className="nx-card">
      <CardHead title={b?.botName ?? botOf(bot).name} close={close} label="Tutup panel" />
      <Load name="Aturan bot" as="lines" of={list}>
        {b ? <Manage b={b} /> : <p className="body">Bot ini sudah dihapus.</p>}
      </Load>
    </section>
  );
}
function Manage({ b }: { b: CustomBot }) {
  const { open, say } = useUi();
  const act = useActions();
  const lock = useLock();
  const busy = useBusy().has(slots.imports);
  const on = !!useBots().data?.items.find((x) => x.botId === b.botId)?.enabled;
  const off = !!lock || busy || on;
  return (
    <>
      {b.usable ? (
        <Rules list={b.summary} />
      ) : (
        <p className="body">Aturan bot ini tidak cocok lagi dengan versi server. Ekspor JSON-nya, minta AI memperbaruinya, lalu ganti aturannya.</p>
      )}
      <div className="ly-two">
        <Button
          variant="neutral"
          onClick={() =>
            void copyText(pretty(b.definition)).then((ok) =>
              say(ok ? "JSON disalin. Teman Anda menempelkannya di Impor bot JSON." : "Browser menolak menyalin. Pakai Ekspor JSON.", true),
            )
          }
        >
          Salin JSON
        </Button>
        <Button variant="neutral" icon="download" onClick={() => saveFile(`${fileName(b.botName)}.json`, pretty(b.definition), "application/json")}>
          Ekspor JSON
        </Button>
      </div>
      <p className="caption nx-muted">
        JSON ini bisa dibagikan ke teman yang diizinkan mengimpor bot. Teman Anda mendapat salinannya sendiri. Lot dan risiko Anda tidak
        ikut.
      </p>
      <div className="ly-two">
        <Button variant="neutral" disabled={off} onClick={() => open({ kind: "import", bot: b.botId })}>
          Ganti aturan
        </Button>
        <Button variant="danger" icon="trash" disabled={off} onClick={() => act.deleteBot(b)}>
          Hapus bot
        </Button>
      </div>
      {on || lock ? <p className="caption nx-muted">{lock ?? "Matikan bot ini dulu untuk mengganti atau menghapusnya."}</p> : null}
    </>
  );
}
