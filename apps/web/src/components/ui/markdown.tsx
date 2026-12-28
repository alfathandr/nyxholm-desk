"use client";

import type { ReactNode } from "react";

const SAFE_URL_RE = /^https?:\/\//i;
const INLINE_SRC = "(`[^`]+`|\\*\\*[^*]+\\*\\*|\\*[^*\\n]+\\*|\\[[^\\]]+\\]\\(([^)\\s]+)\\))";

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const re = new RegExp(INLINE_SRC, "g");
  const out: ReactNode[] = [];
  let last = 0;
  let idx = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) {
      out.push(text.slice(last, m.index));
    }
    const token = m[0];
    const key = `${keyPrefix}-${idx++}`;
    if (token.startsWith("`") && token.endsWith("`")) {
      out.push(
        <code key={key} className="nx-md-code">
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("**") && token.endsWith("**")) {
      out.push(<strong key={key}>{renderInline(token.slice(2, -2), key)}</strong>);
    } else if (token.startsWith("*") && token.endsWith("*")) {
      out.push(<em key={key}>{token.slice(1, -1)}</em>);
    } else if (token.startsWith("[")) {
      const split = token.indexOf("](");
      const label = token.slice(1, split);
      const href = (m[2] ?? "").trim();
      if (SAFE_URL_RE.test(href)) {
        out.push(
          <a key={key} href={href} target="_blank" rel="noopener noreferrer" className="nx-md-link">
            {label}
          </a>,
        );
      } else {
        out.push(label);
      }
    }
    last = m.index + token.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function splitTableRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

const isTableSep = (line: string) => /^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$/.test(line.trim());

/**
 * Renderer Markdown aman tanpa dangerouslySetInnerHTML:
 * mendukung heading, paragraf, bold, italic, kode inline/blok, tabel GFM, daftar, blockquote, hr, dan tautan http(s).
 */
export function Markdown({ text }: { text: string }) {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i]!;
    const trim = line.trim();

    if (!trim) {
      i++;
      continue;
    }

    // Fenced code block
    if (trim.startsWith("```")) {
      const lang = trim.slice(3).trim();
      const buf: string[] = [];
      i++;
      while (i < lines.length && !lines[i]!.trim().startsWith("```")) {
        buf.push(lines[i]!);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push(
        <pre key={`pre-${blocks.length}`} className="nx-md-pre" data-lang={lang || undefined}>
          <code>{buf.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trim)) {
      blocks.push(<hr key={`hr-${blocks.length}`} className="nx-md-hr" />);
      i++;
      continue;
    }

    // Heading
    const hm = /^(#{1,4})\s+(.+)$/.exec(trim);
    if (hm) {
      const level = hm[1]!.length;
      const content = renderInline(hm[2]!, `h-${blocks.length}`);
      blocks.push(
        level <= 2 ? (
          <h3 key={`h-${blocks.length}`} className="nx-md-h">
            {content}
          </h3>
        ) : (
          <h4 key={`h-${blocks.length}`} className="nx-md-h is-sub">
            {content}
          </h4>
        ),
      );
      i++;
      continue;
    }

    // GFM Table
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]!)) {
      const headers = splitTableRow(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i]!.trim() && lines[i]!.includes("|")) {
        rows.push(splitTableRow(lines[i]!));
        i++;
      }
      const key = `tbl-${blocks.length}`;
      blocks.push(
        <div key={key} className="nx-md-table-wrap">
          <table className="nx-md-table">
            <thead>
              <tr>
                {headers.map((h, ci) => (
                  <th key={`${key}-h-${ci}`}>{renderInline(h, `${key}-h-${ci}`)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, ri) => (
                <tr key={`${key}-r-${ri}`}>
                  {headers.map((_, ci) => (
                    <td key={`${key}-r-${ri}-${ci}`}>{renderInline(r[ci] ?? "", `${key}-r-${ri}-${ci}`)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    // Blockquote
    if (trim.startsWith(">")) {
      const buf: string[] = [];
      while (i < lines.length && lines[i]!.trim().startsWith(">")) {
        buf.push(lines[i]!.trim().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push(
        <blockquote key={`q-${blocks.length}`} className="nx-md-quote">
          {renderInline(buf.join(" "), `q-${blocks.length}`)}
        </blockquote>,
      );
      continue;
    }

    // Unordered list
    if (/^[-*]\s+/.test(trim)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i]!.trim())) {
        items.push(lines[i]!.trim().replace(/^[-*]\s+/, ""));
        i++;
      }
      const key = `ul-${blocks.length}`;
      blocks.push(
        <ul key={key} className="nx-md-list">
          {items.map((it, li) => (
            <li key={`${key}-${li}`}>{renderInline(it, `${key}-${li}`)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trim)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i]!.trim())) {
        items.push(lines[i]!.trim().replace(/^\d+\.\s+/, ""));
        i++;
      }
      const key = `ol-${blocks.length}`;
      blocks.push(
        <ol key={key} className="nx-md-list is-num">
          {items.map((it, li) => (
            <li key={`${key}-${li}`}>{renderInline(it, `${key}-${li}`)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    // Paragraph (preserve single line breaks)
    const para: string[] = [];
    while (
      i < lines.length &&
      lines[i]!.trim() &&
      !lines[i]!.trim().startsWith("```") &&
      !lines[i]!.trim().startsWith(">") &&
      !/^#{1,4}\s+/.test(lines[i]!.trim()) &&
      !/^[-*]\s+/.test(lines[i]!.trim()) &&
      !/^\d+\.\s+/.test(lines[i]!.trim()) &&
      !(lines[i]!.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]!))
    ) {
      para.push(lines[i]!);
      i++;
    }
    if (para.length === 0) {
      para.push(line);
      i++;
    }
    const key = `p-${blocks.length}`;
    blocks.push(
      <p key={key} className="nx-md-p">
        {para.map((pl, pi) => (
          <span key={`${key}-${pi}`}>
            {pi > 0 ? <br /> : null}
            {renderInline(pl, `${key}-${pi}`)}
          </span>
        ))}
      </p>,
    );
  }

  return <div className="nx-md">{blocks}</div>;
}
