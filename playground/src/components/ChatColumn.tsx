import type { ChatActivityItem } from "@switch-console/switch-client/contracts/activity";
import type { ChatMessage, ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { type FormEvent, type KeyboardEvent, useEffect, useRef, useState } from "react";
import Markdown from "react-markdown";
import { useDesigns, useDesignsStore } from "../state/designs-context";
import { describe, designs } from "../switch";

/** The agents of the room in a turn now, each with the step it is on. */
function working(items: ReadonlyMap<string, ChatActivityItem> | undefined): { agentId: string; step: string }[] {
  if (items === undefined) return [];
  const turns = [...items.values()].filter(
    (item) => item.kind === "turn" && (item.status === "running" || item.status === "queued"),
  );
  return turns.map((turn) => {
    const steps = [...items.values()]
      .filter((item) => item.turnId === turn.turnId && item.kind !== "turn" && item.kind !== "user-message")
      .sort((a, b) => a.occurredAt.localeCompare(b.occurredAt));
    const last = steps.at(-1);
    return { agentId: turn.agentId, step: last?.title || (turn.status === "queued" ? "Queued" : "Thinking") };
  });
}

const FINISHED = new Set(["completed", "failed", "interrupted", "error"]);

/**
 * Each agent's latest turn that ended without the agent posting anything in
 * the room since it began: the person would otherwise wait for an answer that
 * only the agent's own session saw.
 */
function unposted(
  items: ReadonlyMap<string, ChatActivityItem> | undefined,
  messages: ChatMessage[],
): { agentId: string; failed: boolean; text: string }[] {
  if (items === undefined) return [];
  const latest = new Map<string, ChatActivityItem>();
  for (const item of items.values()) {
    if (item.kind !== "turn" || item.subagent) continue;
    const held = latest.get(item.agentId);
    if (held === undefined || Date.parse(held.createdAt) < Date.parse(item.createdAt))
      latest.set(item.agentId, item);
  }
  return [...latest.values()]
    .filter((turn) => FINISHED.has(turn.status))
    .filter(
      (turn) =>
        !messages.some(
          (message) =>
            message.sender.agentId === turn.agentId && Date.parse(message.sentAt) >= Date.parse(turn.createdAt),
        ),
    )
    .map((turn) => {
      const said = [...items.values()]
        .filter((item) => item.turnId === turn.turnId && item.kind === "assistant-message")
        .sort((a, b) => a.occurredAt.localeCompare(b.occurredAt))
        .at(-1);
      return { agentId: turn.agentId, failed: turn.status !== "completed", text: said?.text || turn.text };
    });
}

function Message({ message, senderName }: { message: ChatMessage; senderName: string }) {
  return (
    <li className={`message message-${message.sender.kind}`}>
      <div className="meta">
        <span className="sender">{senderName}</span>
        <span className="muted">{new Date(message.sentAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span>
      </div>
      <div className="body">
        <Markdown
          components={{
            a: ({ href, children }) => (
              <a href={href} target="_blank" rel="noreferrer noopener">
                {children}
              </a>
            ),
          }}
        >
          {message.body}
        </Markdown>
      </div>
      {message.attachments.length > 0 && (
        <div className="muted">{message.attachments.map((attachment) => attachment.filename).join(", ")}</div>
      )}
    </li>
  );
}

/** The room's messages, newest at the bottom, what its agents are doing, and the box to write in. */
export function ChatColumn({ chat }: { chat: ChatSummary }) {
  const store = useDesignsStore();
  const { rooms, activity, people } = useDesigns();
  const room = rooms.get(chat.roomId);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const newest = room?.messages.at(-1)?.seq;

  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" });
    void store.markRead(chat.roomId).catch((failure: unknown) => setError(describe(failure)));
  }, [store, chat.roomId, newest]);

  const send = async (event?: FormEvent) => {
    event?.preventDefault();
    const body = draft.trim();
    if (body === "" || sending) return;
    setSending(true);
    setError(null);
    try {
      const sent = await designs.sendChatMessage(chat.roomId, {
        requestId: crypto.randomUUID(),
        body,
        threadRootId: null,
        uploadIds: [],
      });
      store.sent(chat.roomId, sent);
      setDraft("");
    } catch (failure) {
      setError(`Not sent: ${describe(failure)}`);
    } finally {
      setSending(false);
    }
  };

  const onKey = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void send();
    }
  };

  const busy = working(activity.get(chat.roomId));
  const silent = unposted(activity.get(chat.roomId), room?.messages ?? []).filter(
    ({ agentId }) => !busy.some((each) => each.agentId === agentId),
  );
  const agentName = (agentId: string) => {
    const agent = chat.agents.find((candidate) => candidate.id === agentId);
    return agent ? (agent.displayName ?? agent.name) : "An agent";
  };
  const roomPeople = people.get(chat.roomId);
  const senderName = (message: ChatMessage) => {
    const { agentId, userId, name } = message.sender;
    if (agentId !== null) {
      const agent = chat.agents.find((candidate) => candidate.id === agentId);
      if (agent) return agent.displayName ?? agent.name;
    }
    if (userId !== null) return roomPeople?.get(userId) ?? name;
    return name;
  };

  return (
    <section className="chat-column">
      <div className="messages">
        {room?.hasMore && (
          <button className="link" disabled={room.loading} onClick={() => void store.loadOlder(chat.roomId)}>
            {room.loading ? "Loading…" : "Show earlier messages"}
          </button>
        )}
        {room === undefined || (room.loading && room.messages.length === 0) ? (
          <p className="muted">Loading messages…</p>
        ) : room.messages.length === 0 ? (
          <p className="muted">Say what you want to design.</p>
        ) : (
          <ul className="plain">
            {room.messages.map((message) => (
              <Message key={message.messageId} message={message} senderName={senderName(message)} />
            ))}
          </ul>
        )}
        {silent.map(({ agentId, failed, text }) => (
          <div key={agentId} className="notice">
            {failed
              ? `${agentName(agentId)}'s last turn ended without an answer in the room.`
              : `${agentName(agentId)} finished without posting an answer to the room.`}
            {text && (
              <details>
                <summary>What it said only to itself</summary>
                <div className="body">{text}</div>
              </details>
            )}
          </div>
        ))}
        {room?.error && <p className="error">Could not load messages: {room.error}</p>}
        <div ref={bottom} />
      </div>
      {busy.length > 0 && (
        <div className="activity">
          {busy.map(({ agentId, step }) => (
            <div key={agentId}>
              <span className="dot" /> {agentName(agentId)}: {step}
            </div>
          ))}
        </div>
      )}
      <form className="composer" onSubmit={(event) => void send(event)}>
        <textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKey}
          placeholder="Message the designer (Enter to send, Shift+Enter for a new line)"
          rows={3}
        />
        <button type="submit" disabled={sending || draft.trim() === ""}>
          {sending ? "Sending…" : "Send"}
        </button>
      </form>
      {error && <p className="error">{error}</p>}
    </section>
  );
}
