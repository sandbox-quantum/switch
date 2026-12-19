import type { ChatAgentChangeSettled, ChatMessage } from "@switch-console/switch-client/contracts/chats";
import type { ChatTimeline } from "@switch-console/switch-client/stores/chat-timeline-store";
import { useEffect, useState } from "react";
import { MessageText } from "../ui/text";

/**
 * Switch asking an agent's owner to approve a change the agent asked for,
 * such as letting someone talk to it: Approve and Drop while it waits, Ask
 * again once it expired. A press sends the command the notice names, with its
 * nonce, under the notice, so Switch checks it exactly as a typed one.
 */
export function AgentChangeNotice({
  message,
  settled,
  timeline,
}: {
  message: ChatMessage;
  settled: ChatAgentChangeSettled | null;
  timeline: ChatTimeline;
}) {
  const change = message.agentChange!;
  const waiting = settled === null || settled.state === "waiting";
  const expiresAt = settled?.expiresAt ?? change.expiresAt;
  const [now, setNow] = useState(Date.now);
  const [sent, setSent] = useState<string | null>(null);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 15_000);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => setSent(null), [settled?.state, expiresAt]);
  const lapsed = now >= expiresAt * 1000;
  const press = (action: "confirm" | "drop" | "again") => {
    setSent(action);
    timeline.send({
      body: `!agent-change ${change.agentName} ${action} ${change.nonce}`,
      threadRootId: message.messageId,
      mentionAgentIds: [],
      mentionUserIds: [],
      mentionSpans: [],
      files: [],
      requestId: null,
    });
  };
  return (
    <div className={`ask${waiting && !lapsed ? "" : " settled"}`}>
      <MessageText body={settled?.text ?? change.text} mentions={[]} />
      {waiting && !lapsed && (
        <div className="row">
          <button className="btn" disabled={sent !== null} onClick={() => press("confirm")}>
            Approve
          </button>
          <button className="btn ghost" disabled={sent !== null} onClick={() => press("drop")}>
            Drop
          </button>
          <span className="muted" style={{ alignSelf: "center", fontSize: 12 }}>
            expires at {new Date(expiresAt * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
          </span>
        </div>
      )}
      {settled?.state === "expired" && (
        <div className="row">
          <button className="btn ghost" disabled={sent !== null} onClick={() => press("again")}>
            Ask again
          </button>
        </div>
      )}
    </div>
  );
}
