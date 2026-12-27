"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTask } from "@/components/akun/frame";
import { CardHead, Dialog, Load } from "@/components/layar/parts";
import { BotBadge, Button, Delta, Icon } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { TextArea, TextField } from "@/components/ui/field";
import { saveNote, type journalApi } from "@/lib/api/journal";
import type { JournalDetail } from "@/lib/api/types/journal";
import { plain } from "@/lib/desk/base";
import { changeText, FLAG_TEXT, groupLabel, level, maker, story } from "@/lib/desk/journal";
import { keys } from "@/lib/desk/keys";
import { explain } from "@/lib/desk/reasons";
import { clock, duration, money, rMultiple, tone } from "@/lib/format";

const TAGS = ["Sesuai rencana", "FOMO", "Balas dendam", "Keluar terlalu cepat", "Saat berita", "Lot terlalu besar"];
const MAX_TAGS = 10;
const RATING = ["Berantakan", "Kurang rapi", "Cukup", "Rapi", "Sangat rapi"];
const TONE = { good: ["check", "nx-up"], bad: ["warning", "nx-warn"], info: ["info", "nx-muted"] } as const;

export function JournalTradeDialog({
  id,
  api,
  base,
  currency,
  tags,
  readOnly,
  onClose,
}: {
  id: string;
  api: ReturnType<typeof journalApi>;
  base: string[];
  currency: string;
  /** Tag yang pernah dipakai di rentang ini. */
  tags: string[];
  readOnly: boolean;
  onClose: () => void;
}) {
  const q = useQuery({ queryKey: [...base, "one", id], queryFn: ({ signal }) => api.one(id, signal) });
  const t = q.data;
  return (
    <Dialog label="Detail trade" onClose={onClose}>
      <div className="nx-sheet">
        <CardHead title={t ? `${t.side === "buy" ? "Buy" : "Sell"} ${t.instrument}` : "Detail trade"} close={onClose} label="Tutup detail trade" />
        <Load name="Trade" of={q}>
          {t ? <Body t={t} currency={currency} /> : null}
          {t && !readOnly ? <Form t={t} known={tags} /> : null}
          {t && readOnly ? <Written t={t} /> : null}
        </Load>
      </div>
    </Dialog>
  );
}

function Body({ t, currency }: { t: JournalDetail; currency: string }) {
  const cash = (v: string) => money(v, currency, true);
  const far = (r: JournalDetail["best"], sign: 1 | -1) =>
    r
      ? [level(t, r.price), r.money === null ? null : money(sign * Number(r.money), currency, true), r.r === null ? null : rMultiple(sign * r.r)]
          .filter(Boolean)
          .join(", ")
      : "Tidak tercatat";
  const rows: [string, string][] = [
    ["Entry", level(t, t.entryPrice)],
    ["Exit", level(t, t.exitPrice)],
    ["Stop Loss awal", level(t, t.firstStopLoss)],
    ["Take Profit awal", level(t, t.firstTakeProfit)],
    ["Harga terbaik", far(t.best, 1)],
    ["Harga terburuk", far(t.worst, -1)],
    ["Lama posisi", duration(t.durationSeconds)],
    ["Sesi saat masuk", t.openedAt ? groupLabel("session", t.session) : "-"],
    ["Hasil dari harga", cash(t.gross)],
    ["Komisi", money(-Number(t.commission), currency, true)],
    ["Swap", cash(t.swap)],
    ["Hasil bersih", cash(t.net)],
  ];
  return (
    <>
      <div className="nx-row" style={{ flexWrap: "wrap" }}>
        <Delta value={cash(t.net)} tone={tone(t.net)} size="xl" />
        {t.r === null ? null : <span className="num-md nx-num">{rMultiple(t.r)}</span>}
        <span className="nx-grow" />
        <BotBadge bot={maker(t)} />
      </div>
      <div className="jr-story body">
        {story(t, currency).map((s) => (
          <p key={s}>{s}</p>
        ))}
      </div>
      {t.flags.length ? (
        <ul className="jr-insights" aria-label="Tanda pada trade ini">
          {t.flags.map((f) => {
            const [text, kind] = FLAG_TEXT[f];
            const [icon, color] = TONE[kind];
            return (
              <li key={f}>
                <span className={color}>
                  <Icon name={icon} size={18} />
                </span>
                <span className="body">{text}</span>
              </li>
            );
          })}
        </ul>
      ) : null}
      <dl className="nx-facts">
        {rows.map(([k, v]) => (
          <div key={k}>
            <dt className="nx-muted">{k}</dt>
            <dd className="nx-num">{v}</dd>
          </div>
        ))}
      </dl>
      {t.changes.length ? (
        <section aria-label="Perubahan selama posisi terbuka">
          <h3 className="label">Perubahan selama posisi terbuka</h3>
          <ol className="jr-steps">
            {t.changes.map((c, i) => (
              <li key={i} className="body">
                <span className="caption nx-muted nx-num">{clock(c.at)}</span>
                <span>{changeText(t, c)}</span>
              </li>
            ))}
          </ol>
        </section>
      ) : null}
      {t.entryReason ? (
        <section aria-label="Alasan entry">
          <h3 className="label">Alasan entry dari {groupLabel("bot", t.botId)}</h3>
          <p className="body jr-note" style={{ marginTop: 4 }}>
            {plain(t.entryReason)}
          </p>
        </section>
      ) : null}
    </>
  );
}

function Written({ t }: { t: JournalDetail }) {
  if (!t.note && !t.rating && !t.tags.length) return <p className="caption nx-muted">Belum ada catatan dari pemilik akun.</p>;
  return (
    <section aria-label="Catatan pemilik akun">
      <h3 className="label">Catatan pemilik akun</h3>
      {t.rating ? <p className="body">Eksekusi: {RATING[t.rating - 1]}</p> : null}
      {t.tags.length ? <p className="body">Tag: {t.tags.join(", ")}</p> : null}
      {t.note ? <p className="body jr-note">{t.note}</p> : null}
    </section>
  );
}

/** Pilihan, bukan kewajiban. Trade tetap tercatat lengkap tanpa ini. */
function Form({ t, known }: { t: JournalDetail; known: string[] }) {
  const client = useQueryClient();
  const [note, setNote] = useState(t.note);
  const [rating, setRating] = useState(t.rating);
  const [tags, setTags] = useState(t.tags);
  const [fresh, setFresh] = useState("");
  const { run, busy, off, note: says } = useTask((e) => explain(e));
  const flip = (tag: string) => setTags(tags.includes(tag) ? tags.filter((x) => x !== tag) : [...tags, tag]);
  const add = () => {
    const tag = fresh.trim();
    if (tag && !tags.includes(tag) && tags.length < MAX_TAGS) setTags([...tags, tag]);
    setFresh("");
  };
  /* Tag yang sudah diketik tetapi belum ditekan Tambah tetap ikut tersimpan. */
  const all = [...new Set([...tags, fresh.trim()].filter(Boolean))].slice(0, MAX_TAGS);
  const same = note === t.note && rating === t.rating && all.join("\n") === t.tags.join("\n");
  const save = () =>
    void run(async () => {
      const saved = await saveNote(t.positionId, { note, rating, tags: all });
      setNote(saved.note);
      setTags(saved.tags);
      setFresh("");
      await client.invalidateQueries({ queryKey: keys.journal });
    }, "Catatan disimpan.");
  return (
    <section className="jr-form" aria-label="Catatan Anda">
      <h3 className="heading">Catatan Anda</h3>
      <div role="group" aria-label="Seberapa rapi eksekusinya" className="nx-field">
        <span className="label">Seberapa rapi eksekusinya?</span>
        <div className="nx-chips">
          {RATING.map((text, i) => (
            <button key={text} type="button" className={cx("nx-chip", rating === i + 1 && "is-active")} aria-pressed={rating === i + 1} onClick={() => setRating(rating === i + 1 ? null : i + 1)}>
              {text}
            </button>
          ))}
        </div>
      </div>
      <div role="group" aria-label="Tag" className="nx-field">
        <span className="label">Tag</span>
        <div className="nx-chips">
          {[...new Set([...TAGS, ...known, ...tags])].map((tag) => (
            <button key={tag} type="button" className={cx("nx-chip", tags.includes(tag) && "is-active")} aria-pressed={tags.includes(tag)} disabled={!tags.includes(tag) && tags.length >= MAX_TAGS} onClick={() => flip(tag)}>
              {tag}
            </button>
          ))}
        </div>
      </div>
      <div className="nx-row" style={{ alignItems: "end" }}>
        <TextField className="nx-grow" label="Tag baru" maxLength={30} value={fresh} onChange={setFresh} onKeyDown={(e) => e.key === "Enter" && add()} />
        <Button variant="neutral" disabled={!fresh.trim() || tags.length >= MAX_TAGS} onClick={add}>
          Tambah
        </Button>
      </div>
      <TextArea
        label="Catatan"
        rows={4}
        maxLength={2000}
        value={note}
        onChange={setNote}
        spellCheck
        placeholder="Kenapa masuk, apa yang berjalan baik, dan apa yang diperbaiki lain kali."
      />
      <Button block loading={busy} disabled={off || same} onClick={save}>
        Simpan catatan
      </Button>
      {says}
    </section>
  );
}
