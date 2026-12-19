import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { observer } from "mobx-react-lite";
import { useState } from "react";
import { usePlayground } from "../state/context";
import { describe } from "../switch";
import { Avatar } from "../ui/avatar";
import { Dialog } from "../ui/dialog";
import { AgentRoomSettings } from "./AgentRoomSettings";

/** The room's own settings: which agent gets the messages that name nobody, or none, and what each agent runs with here. */
export const RoomSettings = observer(function RoomSettings({ chat, onClose }: { chat: ChatSummary; onClose: () => void }) {
  const { workspace } = usePlayground();
  const routing = workspace.items.routing.get(chat.roomId);
  const current = routing?.mode === "one_agent" ? (routing.agent?.id ?? null) : null;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const choose = async (agentId: string | null) => {
    setBusy(true);
    setError(null);
    try {
      await workspace.items.setDefaultAgent(chat.roomId, agentId);
    } catch (failure) {
      setError(describe(failure));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog title="Room settings" onClose={onClose}>
      <div className="field">
        <label>Messages that name nobody go to</label>
        <ul className="people choice">
          {chat.agents.map((agent) => (
            <li key={agent.id}>
              <Avatar name={agent.displayName ?? agent.name} seed={agent.id} agent iconUrl={agent.iconUrl} />
              <span>
                <b>{agent.displayName ?? agent.name}</b>
                <small>@{agent.name}</small>
              </span>
              <input
                type="radio"
                name="default-agent"
                aria-label={`Send to ${agent.displayName ?? agent.name}`}
                checked={current === agent.id}
                disabled={busy || !chat.canManage}
                onChange={() => void choose(agent.id)}
              />
            </li>
          ))}
          <li>
            <span>
              <b>Nobody</b>
              <small>An agent answers only when someone mentions it</small>
            </span>
            <input
              type="radio"
              name="default-agent"
              aria-label="Send to nobody"
              checked={routing !== undefined && current === null}
              disabled={busy || !chat.canManage}
              onChange={() => void choose(null)}
            />
          </li>
        </ul>
        {!chat.canManage && <small className="muted">Only the room's owner and admins can change this.</small>}
        {routing && routing.mode !== "one_agent" && routing.mode !== "mentions_only" && (
          <small className="muted">
            Now: {routing.mode === "follow_ups" ? "the agent someone was last talking with" : "Switch picks an agent"} ({routing.source === "own" ? "set for this room" : "the workspace's default"}).
          </small>
        )}
      </div>
      {error && <div className="inline-error">{error}</div>}
      <AgentRoomSettings roomId={chat.roomId} agents={chat.agents} />
    </Dialog>
  );
});
