"use client";

import { botOf } from "./bot-id";
import { useEffect, useRef, useState } from "react";
import { IconButton, Button, Segmented, Switch } from "./base";
import type { BotId, ShareOrderData, SharePortfolioData, Tone, ShareCardProps, ShareSheetProps, WordmarkProps } from "./types";

/* Wordmark Nyxholm, sama dengan logo/nyxholm-tulisan-terang.svg. */
const MARK: { box: [number, number, number, number]; d: string } = {
  box: [399, 903, 1255, 293],
  d: "M622.3 1194.5C618.8 1193.7 615.6 1192.8 615.0 1192.5C614.4 1192.1 614.0 1185.7 614.0 1176.4C614.0 1162.1 614.1 1160.9 615.8 1161.4C624.8 1164.2 638.5 1164.7 645.1 1162.5C654.2 1159.4 662.4 1149.5 667.4 1135.8L670.1 1128.4L657.5 1097.9C634.4 1042.3 605.0 969.0 605.0 966.8C605.0 966.4 613.6 966.0 624.1 966.0L643.1 966.0L644.7 969.8C647.1 975.4 672.1 1040.8 680.3 1062.7C684.3 1073.3 687.7 1082.0 688.0 1082.0C688.3 1082.0 694.1 1067.5 700.8 1049.8C707.5 1032.0 717.5 1006.0 722.8 992.0L732.6 966.5L751.8 966.2C762.4 966.1 771.0 966.2 771.0 966.5C771.0 966.9 762.0 989.9 750.9 1017.8C721.7 1091.5 710.5 1119.9 705.1 1134.0C692.2 1167.5 682.4 1181.5 666.0 1189.8C654.2 1195.7 636.5 1197.6 622.3 1194.5ZM1208.0 1133.3C1165.4 1128.8 1135.0 1098.7 1131.1 1057.2C1127.6 1020.1 1145.2 987.8 1177.5 972.0C1192.8 964.5 1197.5 963.5 1217.5 963.5C1233.9 963.6 1234.8 963.7 1244.1 966.8C1287.0 981.1 1309.6 1022.4 1300.0 1069.0C1294.3 1096.8 1273.7 1119.9 1246.5 1128.9C1234.2 1132.9 1220.0 1134.6 1208.0 1133.3ZM399.0 1018.5L399.0 907.0L416.2 907.0L433.5 907.0L436.1 910.8C437.5 912.8 453.5 935.4 471.6 961.0C489.6 986.6 512.7 1019.1 522.7 1033.3L541.0 1059.2L541.0 983.1L541.0 907.0L559.5 907.0L578.0 907.0L578.0 1018.5L578.0 1130.0L562.2 1130.0L546.5 1130.0L544.5 1127.0C543.4 1125.3 518.9 1090.8 490.0 1050.2L437.5 976.3L437.2 1053.2L437.0 1130.0L418.0 1130.0L399.1 1130.0L399.0 1018.5ZM777.9 1128.2C778.4 1127.3 791.2 1108.5 806.3 1086.5L833.8 1046.5L826.2 1035.5C819.6 1025.9 801.0 999.1 783.3 973.7L777.8 966.0L799.6 966.2L821.3 966.5L838.5 991.8C848.0 1005.7 855.9 1017.3 856.2 1017.5C856.4 1017.7 864.6 1006.2 874.5 992.0L892.5 966.1L913.8 966.0L935.1 966.0L933.2 968.8C924.9 980.5 914.0 995.8 903.9 1009.7C897.3 1018.8 888.8 1030.6 885.0 1036.0L878.2 1045.8L881.8 1051.2C883.7 1054.1 895.3 1070.9 907.5 1088.5C919.6 1106.1 931.1 1122.6 932.8 1125.2L936.1 1130.0L914.3 1130.0L892.5 1129.9L876.0 1105.4C866.9 1092.0 858.6 1079.8 857.5 1078.5L855.5 1076.0L837.5 1103.0L819.5 1130.0L798.2 1130.0C778.3 1130.0 777.0 1129.9 777.9 1128.2ZM958.0 1016.5L958.0 903.0L976.0 903.0L994.0 903.0L994.0 943.7L994.0 984.4L998.8 979.3C1004.7 972.9 1009.9 969.7 1019.7 966.3C1031.1 962.3 1050.6 962.3 1062.6 966.3C1083.3 973.2 1095.9 987.6 1100.0 1009.2C1100.5 1011.8 1101.2 1040.0 1101.6 1071.9L1102.3 1130.0L1083.7 1130.0L1065.1 1130.0L1064.8 1075.8L1064.5 1021.5L1062.1 1015.6C1052.0 990.5 1015.2 988.2 1000.2 1011.7C994.2 1021.0 994.0 1023.2 994.0 1079.2L994.0 1130.0L976.0 1130.0L958.0 1130.0L958.0 1016.5ZM1334.0 1016.5L1334.0 903.0L1352.0 903.0L1370.0 903.0L1370.0 1016.5L1370.0 1130.0L1352.0 1130.0L1334.0 1130.0L1334.0 1016.5ZM1409.9 1129.6C1409.7 1129.4 1409.6 1092.5 1409.8 1047.6L1410.0 966.0L1427.0 966.0L1444.0 966.0L1444.0 976.0L1444.0 986.1L1450.1 979.5C1472.1 956.0 1519.9 958.1 1538.0 983.4L1541.2 987.8L1547.7 980.9C1574.8 952.3 1630.7 959.1 1646.8 993.1C1653.3 1006.8 1653.3 1006.5 1653.7 1071.2L1654.1 1130.0L1635.6 1130.0L1617.0 1130.0L1617.0 1078.5C1617.0 1044.3 1616.6 1025.3 1615.9 1021.8C1609.2 990.2 1566.9 985.5 1553.1 1014.9L1550.5 1020.5L1550.2 1075.2L1549.9 1130.0L1531.5 1130.0L1513.1 1130.0L1512.8 1074.2C1512.5 1018.5 1512.5 1018.5 1510.2 1013.5C1499.9 991.1 1467.6 988.8 1453.3 1009.4C1446.1 1019.8 1446.0 1021.1 1446.0 1078.6L1446.0 1130.0L1428.2 1130.0C1418.4 1130.0 1410.1 1129.8 1409.9 1129.6ZM1227.9 1099.9C1244.9 1096.0 1260.2 1079.6 1264.0 1061.3C1265.8 1053.0 1264.8 1036.0 1262.1 1028.5C1248.3 989.7 1197.8 983.8 1176.1 1018.5C1166.4 1033.9 1165.8 1057.9 1174.7 1075.5C1177.9 1081.7 1189.0 1092.9 1195.0 1096.0C1204.2 1100.7 1217.6 1102.3 1227.9 1099.9Z",
};
/** Tulisan Nyxholm untuk rail desktop dan bilah atas. Warnanya mengikuti warna teks. */
export function Wordmark({ width = 60 }: WordmarkProps) {
  return (
    <svg
      className="nx-icon"
      width={width}
      height={Math.round((width * MARK.box[3]) / MARK.box[2])}
      viewBox={MARK.box.join(" ")}
      role="img"
      aria-label="Nyxholm"
    >
      <path d={MARK.d} fill="currentColor" fillRule="evenodd" />
    </svg>
  );
}
const SIZES: Record<"post" | "story", [number, number]> = { post: [1080, 1350], story: [1080, 1920] };
const MODE = { live: "Real", demo: "Demo" };

type Data = ShareOrderData & SharePortfolioData;
type Image = { url: string; blob: Blob | null };

function paint(
  ctx: CanvasRenderingContext2D,
  W: number,
  H: number,
  kind: "portfolio" | "order",
  d: Data,
  opt: { money: boolean; levels: boolean },
) {
  /* Selalu tema gelap, apa pun tema aplikasinya. */
  const probe = document.body.appendChild(Object.assign(document.createElement("i"), { hidden: true }));
  probe.dataset.theme = "dark";
  const css = getComputedStyle(probe),
    v = (n: string) => css.getPropertyValue(`--${n}`).trim(),
    family = v("font-sans") || "Figtree, sans-serif";
  const story = H > 1500,
    P = 72,
    lose = d.tone === "down",
    ink = lose ? v("text") : v("on-hero"),
    top = story ? 210 : P,
    split = (story ? 1090 : 770) + (kind === "order" && !opt.levels ? 122 : 0);
  const text = (
    s: string,
    x: number,
    y: number,
    size: number,
    weight: number,
    color: string,
    align: CanvasTextAlign = "left",
    max?: number,
  ) => {
    ctx.font = `${weight} ${size}px ${family}`;
    ctx.fillStyle = color;
    ctx.textAlign = align;
    ctx.textBaseline = "alphabetic";
    let z = size;
    while (max && ctx.measureText(s).width > max && z > 20) {
      z -= 2;
      ctx.font = `${weight} ${z}px ${family}`;
    }
    ctx.fillText(s, x, y);
    return ctx.measureText(s).width;
  };
  const pill = (s: string, x: number, y: number, bg: string | null, fg: string, right?: boolean, line?: boolean) => {
    ctx.font = `700 32px ${family}`;
    const w = ctx.measureText(s).width + 48,
      l = right ? x - w : x;
    ctx.beginPath();
    ctx.roundRect(l, y, w, 60, 30);
    if (line) {
      ctx.strokeStyle = fg;
      ctx.lineWidth = 3;
      ctx.stroke();
    } else {
      ctx.fillStyle = bg ?? "transparent";
      ctx.fill();
    }
    text(s, l + 24, y + 41, 32, 700, fg);
    return w;
  };
  ctx.fillStyle = v("canvas");
  ctx.fillRect(0, 0, W, H);
  ctx.save();
  ctx.beginPath();
  ctx.roundRect(0, -90, W, split + 90, 90);
  ctx.clip();
  if (lose) {
    ctx.fillStyle = v("surface-2");
    ctx.fillRect(0, 0, W, split);
  } else {
    const g = ctx.createLinearGradient(0, 0, W * 0.8, split);
    g.addColorStop(0, v("hero-teal"));
    g.addColorStop(0.7, v("hero-green"));
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, split);
    const r = ctx.createRadialGradient(W, split, 0, W, split, W * 0.95);
    r.addColorStop(0, v("hero-gold"));
    r.addColorStop(1, `${v("hero-gold")}00`);
    ctx.fillStyle = r;
    ctx.fillRect(0, 0, W, split);
  }
  ctx.save();
  const k = 46 / 230;
  ctx.translate(P, top + 6);
  ctx.scale(k, k);
  ctx.translate(-MARK.box[0], -MARK.box[1]);
  ctx.fillStyle = ink;
  ctx.fill(new Path2D(MARK.d), "evenodd");
  ctx.restore();
  pill(kind === "order" ? d.status : d.period, W - P, top, v("hero-chip"), v("on-hero-chip"), true);

  const curve = kind === "order" ? d.line : d.curve,
    cy = story ? 780 : 555,
    ch = split - cy - 46;
  const noR = d.r === "-";
  const lo = Math.min(...curve),
    hi = Math.max(...curve),
    X = (i: number) => P + (i * (W - 2 * P - 14)) / (curve.length - 1),
    Y = (n: number) => cy + (1 - (n - lo) / (hi - lo || 1)) * ch;
  ctx.lineJoin = ctx.lineCap = "round";
  ctx.strokeStyle = ink;
  const path = () => {
    ctx.beginPath();
    curve.forEach((n, i) => (i ? ctx.lineTo(X(i), Y(n)) : ctx.moveTo(X(0), Y(n))));
  };
  if (kind === "order") {
    ctx.globalAlpha = 0.55;
    ctx.lineWidth = 3;
    ctx.setLineDash([4, 12]);
    ctx.beginPath();
    ctx.moveTo(P, Y(curve[d.entryAt]!));
    ctx.lineTo(W - P, Y(curve[d.entryAt]!));
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
  }
  path();
  ctx.lineTo(X(curve.length - 1), split);
  ctx.lineTo(P, split);
  ctx.globalAlpha = 0.1;
  ctx.fillStyle = ink;
  ctx.fill();
  ctx.globalAlpha = 1;
  path();
  ctx.lineWidth = 7;
  ctx.stroke();
  const dot = (i: number, r: number, fill: string) => {
    ctx.beginPath();
    ctx.arc(X(i), Y(curve[i]!), r, 0, 7);
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.lineWidth = 6;
    ctx.stroke();
  };
  if (kind === "order") dot(d.entryAt, 11, lose ? v("surface-2") : v("hero-green"));
  dot(curve.length - 1, 13, ink);
  ctx.restore();

  const y0 = story ? 440 : 252,
    big = opt.money ? d.pnl : kind === "order" ? (noR ? d.pct : d.r) : d.pct;
  if (kind === "order") {
    const w = text(d.symbol, P, y0, 68, 700, ink);
    const s = pill(d.side === "buy" ? "Buy" : "Sell", P + w + 24, y0 - 52, v("hero-chip"), v("on-hero-chip"));
    if (opt.money) text(`${d.lot} lot`, P + w + s + 44, y0 - 11, 36, 600, ink);
  } else text(d.title, P, y0 - 6, 44, 600, ink);
  text(big, P - 6, y0 + (story ? 200 : 180), story ? 210 : 190, 700, lose ? v("down") : ink, "left", W - 2 * P);
  const line2 =
    kind === "order"
      ? noR && !opt.money
        ? "perubahan harga dari entry"
        : [opt.money && !noR && d.r, `Harga ${d.pct}`].filter(Boolean).join("  ·  ")
      : opt.money
        ? [d.pct !== "-" && d.pct, `Ekuitas ${d.balance}`].filter(Boolean).join("  ·  ")
        : d.pct === "-"
          ? "Persen tidak tersedia"
          : (d.note ?? "dari ekuitas awal periode");
  text(line2, P, y0 + (story ? 272 : 246), 40, 600, ink, "left", W - 2 * P);

  /* Bagian bawah: sel angka, lalu baris bot. */
  const cells = (
    kind === "order"
      ? [
          ["Entry", d.entry],
          [d.priceLabel, d.price],
          ["Durasi", d.duration],
          ...(opt.levels
            ? [
                ["Stop Loss", d.sl],
                ["Take Profit", d.tp],
                ["R:R rencana", d.rr],
              ]
            : []),
          /* Nilai yang tidak dikirim backend tidak dicetak. */
        ].filter(([, n]) => n !== "-")
      : d.stats.map((s) => [s.label, s.value])
  ) as [label: string, value: string][];
  const rows = Math.ceil(cells.length / 3),
    footY = H - (story ? 210 : 64),
    bots = kind === "order" ? [] : d.bots,
    /* Lebih dari empat pembuat tetap muat di ruang yang sama. */
    rowH = ((story ? 92 : 74) * 4) / Math.max(4, bots.length);
  const used = rows * 122 + (kind === "order" ? 96 : 28 + bots.length * rowH),
    room = footY - 70 - split;
  let y = split + Math.max(28, (room - used) / 2);
  cells.forEach(([l, n], i) => {
    const x = P + (i % 3) * 324,
      yy = y + Math.floor(i / 3) * 122;
    text(l, x, yy + 34, 32, 500, v("text-muted"));
    text(n, x, yy + 88, 46, 700, v("text"), "left", 296);
  });
  y += rows * 122;
  const rule = (yy: number) => {
    ctx.fillStyle = v("line");
    ctx.fillRect(P, yy, W - 2 * P, 2);
  };
  const who = (id: BotId, yy: number, right: string, tone: Tone) => {
    const b = botOf(id);
    ctx.beginPath();
    ctx.arc(P + 13, yy, 13, 0, 7);
    ctx.fillStyle = v(`bot-${b.v}`);
    ctx.fill();
    text(b.name, P + 46, yy + 13, 38, 600, v("text"));
    if (right) text(right, W - P, yy + 13, 38, 700, v(tone === "down" ? "down" : tone === "up" ? "up" : "text-muted"), "right");
  };
  if (kind === "order") {
    rule(y + 6);
    who(d.bot, y + 60, d.bot === "manual" ? "Dibuka sendiri" : d.bot === "unknown" ? "" : "Dibuka oleh bot", "flat");
  } else {
    y += 14;
    bots.forEach((b, i) => {
      rule(y + i * rowH);
      who(b.bot, y + i * rowH + rowH / 2 + 1, opt.money ? b.pnl : b.pct, b.tone);
    });
  }
  text(d.date, P, footY, 32, 500, v("text-muted"));
  pill(
    MODE[d.mode],
    W - P,
    footY - 42,
    null,
    v(`mode-${d.mode}`),
    true,
    true,
  );
  probe.remove();
}

/** Gambar PNG 1080 px untuk dibagikan. onImage menerima { url, blob } setiap kali gambar selesai dibuat. */
export function ShareCard({
  kind = "portfolio",
  data,
  format = "post",
  showMoney = false,
  showLevels = false,
  onImage,
}: ShareCardProps) {
  const [url, setUrl] = useState<string | null>(null),
    cb = useRef(onImage),
    key = JSON.stringify([kind, data, format, showMoney, showLevels]),
    [W, H] = SIZES[format];
  cb.current = onImage;
  useEffect(() => {
    let on = true;
    let objectUrl: string | null = null;
    const f = (getComputedStyle(document.documentElement).getPropertyValue("--font-sans") || "Figtree").trim();
    Promise.all([500, 600, 700].map((w) => document.fonts.load(`${w} 40px ${f}`)))
      .catch(() => {})
      .then(() => {
        if (!on) return;
        const c = document.createElement("canvas");
        c.width = W;
        c.height = H;
        paint(c.getContext("2d")!, W, H, kind, data as Data, { money: showMoney, levels: showLevels });
        c.toBlob((blob) => {
          if (!on) return;
          const u = blob ? (objectUrl = URL.createObjectURL(blob)) : c.toDataURL("image/png");
          setUrl(u);
          cb.current?.({ url: u, blob });
        }, "image/png");
      });
    return () => {
      on = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
    /* `key` memuat semua masukan gambar. */
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  const d = data as Data;
  const alt =
    kind === "order"
      ? `${d.symbol} ${d.side === "buy" ? "Buy" : "Sell"}, ${showMoney ? d.pnl : d.r === "-" ? d.pct : d.r}, ${d.status}`
      : `${d.title}, ${showMoney ? d.pnl : d.pct}`;
  return (
    <div className="nx-share" style={{ aspectRatio: `${W} / ${H}` }}>
      {/* Gambar data URL buatan kanvas, next/image tidak berguna di sini. */}
      {/* eslint-disable-next-line @next/next/no-img-element */}
      {url ? <img src={url} alt={`Kartu ${alt}`} /> : null}
    </div>
  );
}

/** Panel berbagi. kind "portfolio" memakai periods, kind "order" memakai data. */
export function ShareSheet({
  kind = "portfolio",
  periods = [],
  data,
  onClose,
  onNotice = () => {},
  defaultFormat = "post",
}: ShareSheetProps) {
  const [format, setFormat] = useState(defaultFormat),
    [money, setMoney] = useState(false),
    [levels, setLevels] = useState(false),
    [per, setPer] = useState(periods[0]?.value ?? ""),
    img = useRef<(Image & { shown: string }) | null>(null);
  const d = (kind === "order" ? data : (periods.find((p) => p.value === per) || periods[0])?.data) as Data;
  const file = `nyxholm-${kind === "order" ? `${d.symbol}-${d.side}` : per}-${format}.png`.toLowerCase();
  /* Gambar lama tidak boleh terkirim setelah pilihan diganti, misalnya nominal baru saja dimatikan. */
  const shown = [format, money, levels, per].join();
  const fresh = () => (img.current?.shown === shown ? img.current : null);
  /* Tombol yang ditekan sebelum gambarnya jadi dijalankan begitu gambarnya jadi. */
  const queued = useRef<{ shown: string; act: () => void } | null>(null);
  const press = (act: () => void) => () => {
    if (fresh()) act();
    else queued.current = { shown, act };
  };
  const hasLevels = kind === "order" && [d.sl, d.tp, d.rr].some((v) => v !== "-");
  const asFile = () => fresh()?.blob && new File([img.current!.blob!], file, { type: "image/png" });
  const save = () => {
    const i = fresh();
    if (!i) return;
    const a = document.createElement("a");
    const url = i.blob ? URL.createObjectURL(i.blob) : i.url;
    a.href = url;
    a.download = file;
    document.body.appendChild(a);
    a.click();
    a.remove();
    if (i.blob) setTimeout(() => URL.revokeObjectURL(url), 60_000);
    onNotice("Gambar dikirim ke unduhan.");
  };
  const share = async () => {
    const f = asFile();
    if (!f) return;
    try {
      if (navigator.canShare && navigator.canShare({ files: [f] })) {
        await navigator.share({ files: [f] });
        return;
      }
    } catch (e) {
      if (e instanceof Error && e.name === "AbortError") return;
    }
    try {
      await navigator.clipboard.write([new ClipboardItem({ "image/png": f })]);
      onNotice("Gambar disalin. Tempel di aplikasi chat.");
    } catch {
      save();
    }
  };
  return (
    <section className="nx-card nx-sharesheet" aria-label={kind === "order" ? "Bagikan order" : "Bagikan portfolio"}>
      <header className="nx-row">
        <h2 className="heading nx-grow">{kind === "order" ? `Bagikan ${d.symbol}` : "Bagikan portfolio"}</h2>
        {onClose ? <IconButton variant="ghost" icon="close" label="Tutup panel" onClick={onClose} /> : null}
      </header>
      <div className={`nx-sharestage is-${format}`}>
        <ShareCard
          kind={kind}
          data={d}
          format={format}
          showMoney={money}
          showLevels={levels}
          onImage={(i) => {
            img.current = { ...i, shown };
            const q = queued.current;
            queued.current = null;
            if (q?.shown === shown) q.act();
          }}
        />
      </div>
      <div className="nx-shareopts">
        {kind === "portfolio" && periods.length > 1 ? (
          <Segmented
            variant="quiet"
            size="s"
            label="Periode"
            options={periods.map((p) => ({ value: p.value, label: p.label }))}
            value={per}
            onChange={setPer}
          />
        ) : null}
        <Segmented
          variant="quiet"
          size="s"
          label="Ukuran gambar"
          options={[
            { value: "post", label: "Post 4:5" },
            { value: "story", label: "Story 9:16" },
          ]}
          value={format}
          onChange={setFormat}
        />
        <Switch
          label="Tampilkan nominal"
          hint={kind === "order" ? "Dolar dan jumlah lot ikut tercetak" : "Dolar dan ekuitas ikut tercetak"}
          checked={money}
          onChange={setMoney}
        />
        {hasLevels ? <Switch label="Tampilkan SL dan TP" checked={levels} onChange={setLevels} /> : null}
        {kind === "portfolio" && d.pct === "-" ? (
          <p className="caption">Persen tidak bisa dihitung karena ada setoran, penarikan, atau saldo awal yang tidak diketahui.</p>
        ) : null}
      </div>
      <div className="nx-sheet-act">
        <Button size="l" variant="neutral" icon="download" onClick={press(save)}>
          Simpan
        </Button>
        <Button size="l" icon="share" onClick={press(() => void share())}>
          Bagikan
        </Button>
      </div>
    </section>
  );
}
