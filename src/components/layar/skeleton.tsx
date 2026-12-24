import type { CSSProperties } from "react";
import { cx, Sk } from "@/components/ui/base";

/** Bentuk kerangka mengikuti isi panelnya. Tidak ada angka atau grafik tiruan di dalamnya. */
export type Shape =
  "position" | "positions" | "tiles" | "cards" | "bots" | "rows" | "lines" | "table" | "chart" | "card" | "feed";

const times = (n: number) => Array.from({ length: n }, (_, i) => i);
const Pair = ({ a, b, end }: { a: number; b: number; end?: boolean }) => (
  <span className={end ? "nx-sk-pair is-end" : "nx-sk-pair"}>
    <Sk w={a} h={16} />
    <Sk w={b} />
  </span>
);
const Line = () => (
  <span className="nx-row">
    <Sk w={40} h={40} round />
    <Pair a={84} b={56} />
    <span className="nx-grow" />
    <Pair a={64} b={40} end />
  </span>
);

function Position({ actions = true }: { actions?: boolean }) {
  return (
    <div className="nx-card">
      <Line />
      <Sk h={6} />
      <span className="nx-sk-ends">
        <Pair a={52} b={20} />
        <Pair a={88} b={64} />
        <Pair a={52} b={20} end />
      </span>
      {actions ? <Sk h={44} round /> : null}
    </div>
  );
}

function Body({ as, space }: { as: Shape; space?: number | undefined }) {
  const tall: CSSProperties | undefined = space ? { minHeight: space } : undefined;
  switch (as) {
    case "position":
      return <Position />;
    case "positions":
      return <Position actions={false} />;
    case "tiles":
      return (
        <div className="ly-two">
          {times(4).map((i) => (
            <div key={i} className="nx-card nx-sk-tile">
              <Sk w="70%" h={16} />
              <Sk w="55%" h={22} />
              <Sk w="80%" />
              <span className="nx-grow" />
              <span className="nx-sk-ends">
                <Sk w={56} h={20} round />
                <Sk w={52} h={30} round />
              </span>
            </div>
          ))}
        </div>
      );
    case "cards":
      return times(4).map((i) => (
        <div key={i} className="nx-card">
          <Line />
          <span className="nx-row">
            <Sk w={84} h={24} round />
            <Sk w={64} h={24} round />
          </span>
          <Sk h={62} />
          <span className="nx-sk-ends">
            <Sk w={120} />
            <Sk w={64} h={24} round />
          </span>
        </div>
      ));
    case "bots":
    case "rows":
      return times(as === "bots" ? 4 : 3).map((i) => (
        <div key={i} className="nx-sk-row">
          <Line />
        </div>
      ));
    case "lines":
      return times(4).map((i) => (
        <span key={i} className="ly-row nx-row">
          <Sk w={36} />
          <Sk w={`${80 - i * 9}%`} />
        </span>
      ));
    case "table":
      return (
        <div className="nx-card" style={tall}>
          {times(3).map((i) => (
            <span key={i} className="nx-row" style={{ gap: 20 }}>
              <Sk w={96} h={18} />
              <Sk w={72} h={18} />
              <Sk h={18} />
              <Sk w={64} h={18} />
            </span>
          ))}
        </div>
      );
    case "chart":
      return (
        <div className="nx-sk-chart" style={{ height: space }}>
          {times(5).map((i) => (
            <span key={i} className="nx-row">
              <Sk h={1} />
              <Sk w={48} />
            </span>
          ))}
        </div>
      );
    case "feed":
      return (
        <div className="nx-sk-feed">
          <div className="nx-card">
            <Line />
          </div>
          {times(2).map((i) => (
            <div key={i} className="nx-card">
              <Sk w={112} />
              <Sk h={14} />
              <Sk w="72%" h={14} />
            </div>
          ))}
          <span className="nx-grow" />
          <Sk h={52} round />
        </div>
      );
    case "card":
      return (
        <div className="nx-card" style={tall}>
          <span className="nx-sk-ends">
            <Sk w={128} h={20} />
            <Sk w={52} h={20} round />
          </span>
          <Sk h={14} />
          <Sk w="86%" h={14} />
          <Sk w="60%" h={14} />
          {space && space > 220 ? <span className="nx-sk is-fill nx-grow" /> : null}
        </div>
      );
  }
}

export function Skeleton({ name, as, space }: { name: string; as: Shape; space?: number | undefined }) {
  return (
    <div
      role="status"
      className={cx("nx-sk-box", as === "cards" && "is-cards")}
      style={space && as !== "chart" ? { minHeight: space } : undefined}
    >
      <span className="nx-sr">Memuat {name.toLowerCase()}</span>
      <div aria-hidden className="nx-sk-body">
        <Body as={as} space={space} />
      </div>
    </div>
  );
}
