import type { ChatMentionSpan } from "@switch-console/switch-client/contracts/chats";
import { Fragment, type ReactNode } from "react";
import Markdown from "react-markdown";

/**
 * A message's text with its formatting (bold, lists, code, links) and its
 * mentions marked. Raw HTML in a message is never rendered.
 */
export function MessageText({ body, mentions }: { body: string; mentions: ChatMentionSpan[] }) {
  const names = new Set(
    mentions.map((span) => body.slice(span.offset, span.offset + span.length)).filter((text) => text.startsWith("@")),
  );
  const mark = (children: ReactNode): ReactNode => {
    if (names.size === 0) return children;
    const parts = Array.isArray(children) ? children : [children];
    return parts.map((part, index) => {
      if (typeof part !== "string") return <Fragment key={index}>{part}</Fragment>;
      const pattern = new RegExp(`(${[...names].map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "g");
      return part.split(pattern).map((piece, at) =>
        names.has(piece) ? (
          <span key={`${index}-${at}`} className="mention">
            {piece}
          </span>
        ) : (
          piece
        ),
      );
    });
  };
  return (
    <div className="text">
      <Markdown
        components={{
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noreferrer noopener">
              {children}
            </a>
          ),
          p: ({ children }) => <p>{mark(children)}</p>,
          li: ({ children }) => <li>{mark(children)}</li>,
        }}
      >
        {body}
      </Markdown>
    </div>
  );
}
