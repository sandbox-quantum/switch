import type { ChatMessage } from "@switch-console/switch-client/contracts/chats";
import type { ChatTimeline } from "@switch-console/switch-client/stores/chat-timeline-store";
import { observer } from "mobx-react-lite";
import type { ReactNode } from "react";

type Spec = NonNullable<ChatMessage["ui"]>;
type Element = Spec["elements"][string];

/**
 * A card an agent posted (`ui` on its message): its title, text, fields and
 * table drawn plainly, and its buttons pressed as the person's answer, once.
 * Charts and images show as their caption only.
 */
export const Card = observer(function Card({ message, timeline }: { message: ChatMessage; timeline: ChatTimeline }) {
  const spec = message.ui;
  if (!spec) return null;
  const answered = message.uiAnswer;
  const press = timeline.cardPresses.get(message.messageId);
  const draw = (id: string): ReactNode => {
    const element: Element | undefined = spec.elements[id];
    if (!element) return null;
    const kids = (element.children ?? []).map((child) => <div key={child}>{draw(child)}</div>);
    switch (element.type) {
      case "Card":
        return (
          <>
            {element.props.title && <b className="card-title">{element.props.title}</b>}
            {element.props.subtitle && <span className="muted">{element.props.subtitle}</span>}
            {kids}
          </>
        );
      case "Text":
        return <p className={element.props.style === "muted" ? "muted" : undefined} style={element.props.style === "bold" ? { fontWeight: 600 } : undefined}>{element.props.content}</p>;
      case "Field":
        return (
          <div className="card-field">
            <span className="muted">{element.props.label}</span> {element.props.value}
          </div>
        );
      case "Table":
        return (
          <table className="card-table">
            <thead>
              <tr>{element.props.headers.map((header) => <th key={header}>{header}</th>)}</tr>
            </thead>
            <tbody>
              {element.props.rows.map((row, index) => (
                <tr key={index}>{row.map((cell, at) => <td key={at}>{cell}</td>)}</tr>
              ))}
            </tbody>
          </table>
        );
      case "Actions":
        return <div className="row">{kids}</div>;
      case "Button":
        return (
          <button
            className={`btn ${element.props.style === "primary" ? "" : "ghost"}`}
            disabled={answered !== null || press?.state === "pressing"}
            onClick={() => timeline.press(message.messageId, element.props.id)}
          >
            {element.props.label}
          </button>
        );
      case "LinkButton":
        return (
          <a className="btn ghost" href={element.props.url} target="_blank" rel="noreferrer noopener">
            {element.props.label}
          </a>
        );
      default:
        return <>{kids}</>;
    }
  };
  return (
    <div className="ask settled card">
      {draw(spec.root)}
      {answered && <span className="muted">Answered{answered.by ? ` by ${answered.by}` : ""}</span>}
      {press?.state === "failed" && <span className="error-text">The answer was not sent{press.error ? `: ${press.error}` : "."}</span>}
    </div>
  );
});
