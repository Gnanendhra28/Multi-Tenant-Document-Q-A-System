"use client";

import React from "react";

type Block =
  | { type: "heading"; text: string }
  | { type: "ul"; items: string[] }
  | { type: "ol"; items: string[] }
  | { type: "paragraph"; text: string };

const HEADING_RE = /^#{1,4}\s+(.+)$/;
const STANDALONE_BOLD_HEADER_RE = /^\*\*([^*]+?)\*\*:?$/;
const UL_ITEM_RE = /^(?:[-*•])\s+(.+)$/;
const OL_ITEM_RE = /^\d+[.)]\s+(.+)$/;

function renderInline(text: string): React.ReactNode[] {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`|\[\d+\])/g);
  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return (
        <strong key={idx} className="font-semibold text-[var(--text-primary)]">
          {part.slice(2, -2)}
        </strong>
      );
    }
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      return (
        <code
          key={idx}
          className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[12px] text-[var(--text-primary)]"
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    if (/^\[\d+\]$/.test(part)) {
      return (
        <sup
          key={idx}
          className="ml-0.5 inline-flex items-center rounded bg-[var(--accent-soft)] px-1 py-0.5 font-mono text-[10px] font-semibold text-[#c7d0fe]"
        >
          {part}
        </sup>
      );
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

function parseBlocks(answer: string): Block[] {
  const lines = answer.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let paraBuffer: string[] = [];

  const flushParagraph = () => {
    if (paraBuffer.length > 0) {
      blocks.push({ type: "paragraph", text: paraBuffer.join(" ") });
      paraBuffer = [];
    }
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushParagraph();
      continue;
    }

    const headingMatch = HEADING_RE.exec(trimmed);
    if (headingMatch) {
      flushParagraph();
      blocks.push({ type: "heading", text: headingMatch[1].trim() });
      continue;
    }

    const boldHeaderMatch = STANDALONE_BOLD_HEADER_RE.exec(trimmed);
    if (boldHeaderMatch) {
      flushParagraph();
      blocks.push({
        type: "heading",
        text: boldHeaderMatch[1].trim().replace(/:$/, ""),
      });
      continue;
    }

    const ulMatch = UL_ITEM_RE.exec(trimmed);
    if (ulMatch) {
      flushParagraph();
      const last = blocks[blocks.length - 1];
      if (last && last.type === "ul") {
        last.items.push(ulMatch[1].trim());
      } else {
        blocks.push({ type: "ul", items: [ulMatch[1].trim()] });
      }
      continue;
    }

    const olMatch = OL_ITEM_RE.exec(trimmed);
    if (olMatch) {
      flushParagraph();
      const last = blocks[blocks.length - 1];
      if (last && last.type === "ol") {
        last.items.push(olMatch[1].trim());
      } else {
        blocks.push({ type: "ol", items: [olMatch[1].trim()] });
      }
      continue;
    }

    paraBuffer.push(trimmed);
  }
  flushParagraph();

  // Structure dense multi-sentence LLM prose (2+ substantial sentences) cleanly into Summary + Key Details
  // when the model did not emit explicit Markdown headings or lists.
  if (blocks.length === 1 && blocks[0].type === "paragraph") {
    const sents = blocks[0].text
      .split(/(?<=[.!?])\s+(?=[A-Z])/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (sents.length >= 2 && blocks[0].text.length >= 160) {
      return [
        { type: "heading", text: "Summary" },
        { type: "paragraph", text: sents[0] },
        { type: "heading", text: "Key Details" },
        { type: "ul", items: sents.slice(1) },
      ];
    }
  }
  return blocks;
}

export function FormattedAnswer({ answer }: { answer: string }) {
  const blocks = parseBlocks(answer);
  if (blocks.length === 0) {
    return null;
  }

  return (
    <div className="space-y-2.5 text-[14px] leading-relaxed text-[var(--text-primary)]">
      {blocks.map((block, idx) => {
        if (block.type === "heading") {
          return (
            <h3
              key={idx}
              className="pt-1 text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--text-secondary)] first:pt-0"
            >
              {renderInline(block.text)}
            </h3>
          );
        }
        if (block.type === "ul") {
          return (
            <ul
              key={idx}
              className="list-disc space-y-1.5 pl-5 text-[var(--text-primary)]"
            >
              {block.items.map((item, i) => (
                <li key={i} className="pl-0.5">
                  {renderInline(item)}
                </li>
              ))}
            </ul>
          );
        }
        if (block.type === "ol") {
          return (
            <ol
              key={idx}
              className="list-decimal space-y-1.5 pl-5 text-[var(--text-primary)]"
            >
              {block.items.map((item, i) => (
                <li key={i} className="pl-0.5">
                  {renderInline(item)}
                </li>
              ))}
            </ol>
          );
        }
        return <p key={idx}>{renderInline(block.text)}</p>;
      })}
    </div>
  );
}
