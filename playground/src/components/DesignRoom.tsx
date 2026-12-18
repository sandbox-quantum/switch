import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { useEffect, useState } from "react";
import { useDesigns, useDesignsStore } from "../state/designs-context";
import { ChatColumn } from "./ChatColumn";
import { DesignPanel } from "./DesignPanel";
import { InviteDialog } from "./InviteDialog";
import { StreamBadge } from "./StreamBadge";

/** One design: the chat with its agents on the left, the design itself on the right. */
export function DesignRoom({ roomId, session }: { roomId: string; session: SessionState }) {
  const store = useDesignsStore();
  const { chats, stream, routingErrors } = useDesigns();
  const [inviting, setInviting] = useState(false);
  const chat = chats?.find((candidate) => candidate.roomId === roomId);

  useEffect(() => {
    void store.openRoom(roomId);
  }, [store, roomId]);

  if (chats === null) return <main className="centered muted">Loading…</main>;
  if (chat === undefined)
    return (
      <main className="centered">
        <p>This design is not one of yours, or it is gone.</p>
        <a href="#/">Back to designs</a>
      </main>
    );

  return (
    <main className="room">
      <header className="room-head">
        <a href="#/" className="back">
          ← Designs
        </a>
        <h1>{chat.name}</h1>
        <span className="muted">
          {chat.agents.map((agent) => agent.displayName ?? agent.name).join(", ")}
          {chat.memberCount > 1 ? ` · ${chat.memberCount} people` : ""}
        </span>
        <StreamBadge stream={stream} />
        <button onClick={() => setInviting(true)}>Invite</button>
      </header>
      {routingErrors.get(roomId) && <p className="error banner">{routingErrors.get(roomId)}</p>}
      <div className="room-body">
        <ChatColumn chat={chat} />
        <DesignPanel chat={chat} />
      </div>
      {inviting && <InviteDialog chat={chat} session={session} onClose={() => setInviting(false)} />}
    </main>
  );
}
