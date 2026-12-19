import type { ChatAgent } from "@switch-console/switch-client/contracts/chats";
import {
  agentTargets,
  filterMentionAgents,
  filterMentionPeople,
  type MentionPerson,
  mentionPayload,
  mentionQuery,
  mentionTokens,
  personTargets,
} from "@switch-console/switch-client/model/mentions";
import type { ChatTimeline } from "@switch-console/switch-client/stores/chat-timeline-store";
import { type KeyboardEvent, useLayoutEffect, useRef, useState } from "react";
import { Avatar } from "../ui/avatar";
import { ArrowUp, At } from "../ui/icons";

type Suggestion =
  | { kind: "agent"; id: string; label: string; insert: string; agent: ChatAgent }
  | { kind: "person"; id: string; label: string; insert: string };

const DRAFTS = "playground.draft.";

/**
 * Where a message is written: grows with its text, suggests the room's agents
 * and people after `@`, sends on Enter (Shift+Enter for a new line).
 */
export function Composer({
  roomId,
  timeline,
  agents,
  people,
  designerName,
  routingMode,
}: {
  roomId: string;
  timeline: ChatTimeline;
  agents: ChatAgent[];
  people: MentionPerson[];
  /** Who messages that name nobody go to; null when they go to no single agent. */
  designerName: string | null;
  routingMode: "auto_route" | "follow_ups" | "mentions_only" | "one_agent" | null;
}) {
  const [text, setText] = useState(() => localStorage.getItem(DRAFTS + roomId) ?? "");
  const [caret, setCaret] = useState(0);
  const [selected, setSelected] = useState(0);
  const [dismissed, setDismissed] = useState<number | null>(null);
  const area = useRef<HTMLTextAreaElement>(null);

  useLayoutEffect(() => {
    const element = area.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, 220)}px`;
  }, [text]);

  const save = (next: string) => {
    setText(next);
    if (next) localStorage.setItem(DRAFTS + roomId, next);
    else localStorage.removeItem(DRAFTS + roomId);
  };

  const query = mentionQuery(text, caret);
  const open = query !== null && dismissed !== query.start;
  const suggestions: Suggestion[] = open
    ? [
        ...filterMentionAgents(agents, query.query).map(
          (agent): Suggestion => ({ kind: "agent", id: agent.id, label: agent.displayName ?? agent.name, insert: agent.name, agent }),
        ),
        ...filterMentionPeople(people, query.query).map(
          (person): Suggestion => ({ kind: "person", id: person.userId, label: person.name, insert: person.name }),
        ),
      ].slice(0, 6)
    : [];

  const pick = (suggestion: Suggestion) => {
    if (!query) return;
    const before = text.slice(0, query.start);
    const after = text.slice(caret);
    const inserted = `@${suggestion.insert} `;
    const next = before + inserted + after;
    save(next);
    const at = before.length + inserted.length;
    requestAnimationFrame(() => {
      area.current?.focus();
      area.current?.setSelectionRange(at, at);
      setCaret(at);
    });
    setSelected(0);
  };

  const startMention = () => {
    const element = area.current;
    const at = element?.selectionStart ?? text.length;
    const needsSpace = at > 0 && !/\s/.test(text[at - 1] ?? "");
    const next = `${text.slice(0, at)}${needsSpace ? " " : ""}@${text.slice(at)}`;
    save(next);
    const position = at + (needsSpace ? 2 : 1);
    requestAnimationFrame(() => {
      element?.focus();
      element?.setSelectionRange(position, position);
      setCaret(position);
      setDismissed(null);
    });
  };

  const send = () => {
    const body = text.trim();
    if (!body) return;
    const tokens = mentionTokens(body, [...agentTargets(agents), ...personTargets(people)]);
    timeline.send({ body, threadRootId: null, files: [], requestId: null, ...mentionPayload(tokens, true) });
    save("");
  };

  const onKey = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (suggestions.length > 0) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        setSelected((index) => (index + (event.key === "ArrowDown" ? 1 : suggestions.length - 1)) % suggestions.length);
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        pick(suggestions[Math.min(selected, suggestions.length - 1)]);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        setDismissed(query?.start ?? null);
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send();
    }
  };

  return (
    <form
      className="composer"
      onSubmit={(event) => {
        event.preventDefault();
        send();
      }}
    >
      {suggestions.length > 0 && (
        <ul className="suggest" role="listbox" aria-label="Mention">
          {suggestions.map((suggestion, index) => (
            <li key={`${suggestion.kind}:${suggestion.id}`}>
              <button
                type="button"
                role="option"
                aria-selected={index === selected}
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => pick(suggestion)}
              >
                <Avatar
                  name={suggestion.label}
                  seed={suggestion.id}
                  agent={suggestion.kind === "agent"}
                  iconUrl={suggestion.kind === "agent" ? suggestion.agent.iconUrl : null}
                  size="sm"
                />
                {suggestion.label}
                <small>{suggestion.kind === "agent" ? `@${suggestion.insert} · agent` : "person"}</small>
              </button>
            </li>
          ))}
        </ul>
      )}
      <textarea
        ref={area}
        rows={2}
        value={text}
        placeholder={
          designerName
            ? `Tell ${designerName.toLowerCase() === "designer" ? "the designer" : designerName} what to change`
            : "Mention an agent with @ to ask it something"
        }
        aria-label="Message"
        onChange={(event) => {
          save(event.target.value);
          setCaret(event.target.selectionStart);
          setDismissed(null);
        }}
        onSelect={(event) => setCaret(event.currentTarget.selectionStart)}
        onKeyDown={onKey}
      />
      <div className="row">
        <button type="button" className="icon-btn" aria-label="Mention someone" title="Mention someone" onClick={startMention}>
          <At />
        </button>
        <span className="hint">
          {designerName
            ? `Goes to ${designerName} unless you mention someone`
            : routingMode === "mentions_only"
              ? "Reaches only the agents you mention"
              : routingMode === null
                ? " "
                : "Reaches the agent you're talking with, or mention one"}
        </span>
        <button type="submit" className="send" aria-label="Send" disabled={!text.trim()}>
          <ArrowUp />
        </button>
      </div>
    </form>
  );
}
