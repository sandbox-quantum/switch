import { type FormEvent, useState } from "react";
import { navigate } from "../App";
import { config } from "../config";
import { useDesigns, useDesignsStore } from "../state/designs-context";
import { agents, describe, designs } from "../switch";
import { StreamBadge } from "./StreamBadge";

function when(iso: string | undefined): string {
  if (iso === undefined) return "";
  const date = new Date(iso);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString();
}

/** Every design room the person is in, newest activity first, and a way to start one. */
export function DesignList() {
  const { chats, listError, stream } = useDesigns();
  return (
    <main className="list-page">
      <div className="list-head">
        <h1>Designs</h1>
        <StreamBadge stream={stream} />
      </div>
      <NewDesign />
      {listError && <p className="error">{listError}</p>}
      {chats === null && !listError && <p className="muted">Loading designs…</p>}
      {chats !== null && chats.length === 0 && <p className="muted">No designs yet. Start one above.</p>}
      {chats !== null && chats.length > 0 && (
        <ul className="designs">
          {chats.map((chat) => (
            <li key={chat.roomId}>
              <a href={`#/d/${encodeURIComponent(chat.roomId)}`}>
                <span className="name">{chat.name}</span>
                {chat.unreadCount > 0 && <span className="unread">{chat.unreadCount}</span>}
                <span className="preview muted">
                  {chat.lastMessage ? `${chat.lastMessage.senderName}: ${chat.lastMessage.preview}` : "No messages yet"}
                </span>
                <span className="when muted">{when(chat.lastMessage?.sentAt)}</span>
              </a>
            </li>
          ))}
        </ul>
      )}
    </main>
  );
}

/** Makes a design room with the configured designer agent in it, or says why it could not. */
function NewDesign() {
  const store = useDesignsStore();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const create = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const designer = await agents.agentNamed(config.designerAgent());
      const chat = await designs.createChat({
        agentIds: [designer.id],
        name: name.trim(),
        requestId: crypto.randomUUID(),
        greeting: null,
        kind: "group",
      });
      store.changed(chat);
      await store.setUpDesign(chat.roomId, chat.name, designer.id);
      setName("");
      navigate({ page: "design", roomId: chat.roomId });
    } catch (failure) {
      setError(`Could not start the design: ${describe(failure)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="new-design" onSubmit={(event) => void create(event)}>
      <input placeholder="Name your design" value={name} onChange={(e) => setName(e.target.value)} required maxLength={120} />
      <button type="submit" disabled={busy || name.trim() === ""}>
        {busy ? "Starting…" : "New design"}
      </button>
      {error && <p className="error">{error}</p>}
    </form>
  );
}
