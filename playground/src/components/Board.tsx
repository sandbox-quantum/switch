import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { observer } from "mobx-react-lite";
import { forwardRef, useEffect, useImperativeHandle, useState } from "react";
import { usePlayground } from "../state/context";
import { describe, designs } from "../switch";
import { External, Reload } from "../ui/icons";
import { Canvas, type Device } from "./Canvas";

type Size = Device;
type Shown = { status: "loading" } | { status: "error"; message: string } | { status: "ready"; src: string };

export type BoardHandle = { flash: () => void };

function savedAt(iso: string): string {
  const date = new Date(iso);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? `saved at ${date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`
    : `saved ${date.toLocaleDateString([], { day: "numeric", month: "short" })}`;
}

/**
 * The design on its board: the page from the design store in a sandboxed
 * frame, with a tab for each page when the design has several, asked for again with a fresh pass whenever a new version is saved,
 * so everyone in the room sees it without reloading.
 */
export const Board = observer(
  forwardRef<BoardHandle, { chat: ChatSummary; designerId: string | null; onBack: (() => void) | null }>(function Board(
    { chat, designerId, onBack },
    ref,
  ) {
    const { workspace, toast } = usePlayground();
    const items = workspace.items;
    const design = items.design(chat.roomId);
    const pages = items.pages.get(chat.roomId) ?? [];
    const error = items.errors.get(chat.roomId);
    const freshAt = items.freshAt.get(chat.roomId);
    const [size, setSize] = useState<Size>("desktop");
    const [shown, setShown] = useState<Shown>({ status: "loading" });
    const [reloads, setReloads] = useState(0);
    const [flashing, setFlashing] = useState(0);
    const [settingUp, setSettingUp] = useState(false);
    useImperativeHandle(ref, () => ({ flash: () => setFlashing(Date.now()) }), []);

    useEffect(() => {
      if (design === undefined) void items.load(chat.roomId);
    }, [items, chat.roomId, design]);

    const itemId = design?.itemId ?? null;
    const revision = design?.revision ?? 0;
    useEffect(() => {
      if (itemId === null || revision === 0) return;
      let current = true;
      setShown((held) => (held.status === "ready" ? held : { status: "loading" }));
      designs.itemPass(chat.roomId, itemId, "read").then(
        (pass) => {
          if (current) setShown({ status: "ready", src: `${pass.url.replace(/\/$/, "")}/view/${pass.pass}/` });
        },
        (failure: unknown) => {
          if (current) setShown({ status: "error", message: describe(failure) });
        },
      );
      return () => {
        current = false;
      };
    }, [chat.roomId, itemId, revision, reloads]);

    const recent = freshAt !== undefined && Date.now() - freshAt < 6000;
    const designer = chat.agents.find((agent) => agent.id === designerId);
    const designerName = designer ? (designer.displayName ?? designer.name) : "the designer";

    const setUp = async () => {
      if (!designerId) return;
      setSettingUp(true);
      await items.attach(chat.roomId, chat.name);
      setSettingUp(false);
    };

    let stage;
    if (design === undefined && !error)
      stage = (
        <Canvas device={size}>
          <div className="frame-wrap skel" aria-label="Loading the design" />
        </Canvas>
      );
    else if (!design)
      stage = (
        <div className="board-state">
          <h2>No design attached</h2>
          <p>{error ?? "This room has no design yet, so there is nothing to show."}</p>
          <button className="btn" disabled={settingUp || !designerId} onClick={() => void setUp()}>
            {settingUp ? "Attaching…" : "Attach a design"}
          </button>
        </div>
      );
    else if (revision === 0)
      stage = (
        <div className="board-state">
          <h2>Nothing published yet</h2>
          <p>{designer ? `${designerName} hasn't published anything yet.` : "Nothing has been published yet."} Ask for a first version in the chat; it shows here the moment it is saved.</p>
        </div>
      );
    else if (shown.status === "error")
      stage = (
        <div className="board-state">
          <h2>The design could not be shown</h2>
          <p>Switch would not give a pass to view it: {shown.message}</p>
          <button className="btn ghost" onClick={() => setReloads((count) => count + 1)}>
            Try again
          </button>
        </div>
      );
    else if (shown.status === "loading")
      stage = (
        <Canvas device={size}>
          <div className="frame-wrap skel" aria-label="Loading the design" />
        </Canvas>
      );
    else
      stage = (
        <Canvas device={size}>
        <div className={`frame-wrap${recent || Date.now() - flashing < 1500 ? " reloading" : ""}`} key={`${shown.src}`}>
          <iframe
            title={`Design: ${chat.name}${pages.length > 1 && design ? `, ${design.title}` : ""}`}
            src={shown.src}
            sandbox="allow-scripts allow-forms allow-modals allow-popups"
            referrerPolicy="no-referrer"
          />
        </div>
        </Canvas>
      );

    return (
      <section className="canvas" aria-label="The design">
        <div className="bar">
          {onBack && (
            <button className="btn ghost" onClick={onBack}>
              ‹ Chat
            </button>
          )}
          <div className="ver">
            {design && revision > 0 ? (
              <>
                <span className="v">v{revision}</span>
                <small>{savedAt(design.updatedAt)}</small>
                {recent && <span className="fresh" key={freshAt}>New version</span>}
              </>
            ) : (
              <small>{design ? "No version yet" : " "}</small>
            )}
          </div>
          <div className="seg" role="group" aria-label="Preview size">
            {(["desktop", "tablet", "phone"] as const).map((each) => (
              <button key={each} aria-pressed={size === each} onClick={() => setSize(each)}>
                {each[0].toUpperCase() + each.slice(1)}
              </button>
            ))}
          </div>
          <button className="icon-btn" aria-label="Reload" title="Reload" disabled={revision === 0} onClick={() => setReloads((count) => count + 1)}>
            <Reload />
          </button>
          <button
            className="icon-btn"
            aria-label="Open in a new tab"
            title="Open in a new tab"
            disabled={itemId === null || revision === 0}
            onClick={() => {
              if (itemId === null) return;
              const tab = window.open("about:blank", "_blank");
              if (tab) tab.opener = null;
              designs.itemPass(chat.roomId, itemId, "read").then(
                (pass) => {
                  if (tab) tab.location.href = `${pass.url.replace(/\/$/, "")}/view/${pass.pass}/`;
                },
                (failure: unknown) => {
                  tab?.close();
                  toast(`The design could not be opened: ${describe(failure)}`);
                },
              );
            }}
          >
            <External />
          </button>
        </div>
        {pages.length > 1 && design && (
          <nav className="pages" aria-label="Pages">
            {pages.map((page, index) => (
              <button
                key={page.itemId}
                aria-current={page.itemId === design.itemId ? "page" : undefined}
                onClick={() => items.show(chat.roomId, page.itemId)}
                title={page.revision > 0 ? `${page.title}, v${page.revision}` : `${page.title}, nothing published yet`}
              >
                {index === 0 && page.title === chat.name ? "Home" : page.title}
                {page.itemId !== design.itemId && items.pageIsNew(page) && <span className="dot" aria-label="new version" />}
              </button>
            ))}
          </nav>
        )}
        {stage.type === Canvas ? stage : <div className="stage">{stage}</div>}
      </section>
    );
  }),
);
