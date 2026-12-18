import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import type { RoomItem } from "@switch-console/switch-client/contracts/items";
import { useEffect, useState } from "react";
import { DESIGN_ITEM_TYPE, DESIGN_PLUGIN } from "../config";
import { useDesigns, useDesignsStore } from "../state/designs-context";
import { describe, designs } from "../switch";

type Shown = { status: "loading" } | { status: "error"; message: string } | { status: "ready"; src: string };

/**
 * The design, as the design store serves it, in a sandboxed frame. A fresh
 * read pass is asked for whenever the design's revision changes, so every
 * open copy of the room shows the new version without a reload.
 */
export function DesignPanel({ chat }: { chat: ChatSummary }) {
  const store = useDesignsStore();
  const { items, itemErrors } = useDesigns();
  const held = items.get(chat.roomId);
  const design: RoomItem | undefined = [...(held?.values() ?? [])].find(
    (item) => item.type === DESIGN_ITEM_TYPE && item.plugin.slug === DESIGN_PLUGIN,
  );
  const [shown, setShown] = useState<Shown>({ status: "loading" });
  const [reloads, setReloads] = useState(0);
  const [settingUp, setSettingUp] = useState(false);

  useEffect(() => {
    if (design === undefined) return;
    let current = true;
    setShown({ status: "loading" });
    designs.itemPass(chat.roomId, design.itemId, "read").then(
      (pass) => {
        if (current)
          setShown({ status: "ready", src: `${pass.url.replace(/\/$/, "")}/view/${pass.pass}/` });
      },
      (error: unknown) => {
        if (current) setShown({ status: "error", message: describe(error) });
      },
    );
    return () => {
      current = false;
    };
  }, [chat.roomId, design?.itemId, design?.revision, reloads]);

  if (held === undefined) {
    const error = itemErrors.get(chat.roomId);
    return <section className="design-panel">{error ? <p className="error">{error}</p> : <p className="muted">Loading…</p>}</section>;
  }

  if (design === undefined) {
    const setUp = async () => {
      setSettingUp(true);
      await store.createDesignItem(chat.roomId, chat.name);
      setSettingUp(false);
    };
    return (
      <section className="design-panel">
        <div className="centered-block">
          <p className="muted">This design room has no design attached yet.</p>
          {itemErrors.get(chat.roomId) && <p className="error">{itemErrors.get(chat.roomId)}</p>}
          <button disabled={settingUp} onClick={() => void setUp()}>
            {settingUp ? "Setting up…" : "Set up the design"}
          </button>
        </div>
      </section>
    );
  }

  return (
    <section className="design-panel design-panel-live">
      <div className="design-bar">
        <span className="muted">
          {design.revision === 0 ? "Nothing published yet" : `Version ${design.revision}`} · updated{" "}
          {new Date(design.updatedAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
        </span>
        <button className="link" onClick={() => setReloads((count) => count + 1)}>
          Reload
        </button>
        {shown.status === "ready" && (
          <a className="link" href={shown.src} target="_blank" rel="noreferrer noopener">
            Open in a new tab
          </a>
        )}
      </div>
      {shown.status === "loading" && <p className="muted">Loading the design…</p>}
      {shown.status === "error" && <p className="error">Could not show the design: {shown.message}</p>}
      {shown.status === "ready" && (
        <iframe
          key={shown.src}
          className="design-frame"
          title={`Design: ${chat.name}`}
          src={shown.src}
          sandbox="allow-scripts allow-forms allow-modals"
          referrerPolicy="no-referrer"
        />
      )}
    </section>
  );
}
