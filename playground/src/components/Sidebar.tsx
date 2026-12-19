import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { observer } from "mobx-react-lite";
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { href, navigate } from "../route";
import { usePlayground } from "../state/context";
import { SERVER as SERVER_ID } from "../state/workspace";
import { describe } from "../switch";
import { Avatar, colourOf } from "../ui/avatar";
import { Dialog } from "../ui/dialog";
import { Logo, Moon, More, Plus, Sun, Trash } from "../ui/icons";
import { NewDesignDialog } from "./NewDesignDialog";

/** A message preview as plain text: the formatting marks a message carries, dropped. */
function plain(text: string): string {
  return text
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/(\*\*|__|\*|_|~~|`)/g, "")
    .replace(/^\s{0,3}(#{1,6}|>|[-*+]|\d+\.)\s+/gm, "")
    .replace(/\s+/g, " ")
    .trim();
}

function ago(iso: string): string {
  const minutes = Math.round((Date.now() - Date.parse(iso)) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return new Date(iso).toLocaleDateString([], { day: "numeric", month: "short" });
}

/** A design's thumbnail: its own two colours, so designs are told apart at a glance. */
function Thumb({ seed }: { seed: string }) {
  return (
    <span className="thumb" aria-hidden="true">
      <i style={{ background: colourOf(seed) }} />
      <i style={{ background: `color-mix(in srgb, ${colourOf(seed)} 8%, var(--panel))` }} />
    </span>
  );
}

const Row = observer(function Row({ chat, current, namesake }: { chat: ChatSummary; current: boolean; namesake: boolean }) {
  const { workspace } = usePlayground();
  const unread = current ? 0 : workspace.chats.unread(chat.roomId);
  const design = workspace.items.design(chat.roomId);
  const last = chat.lastMessage;
  const seq = last?.seq ?? 0;
  const seen = useRef(seq);
  const [flash, setFlash] = useState(false);
  const [deleting, setDeleting] = useState(false);
  useEffect(() => {
    if (seq > seen.current && !current) {
      setFlash(true);
      const timer = setTimeout(() => setFlash(false), 1600);
      seen.current = seq;
      return () => clearTimeout(timer);
    }
    seen.current = seq;
  }, [seq, current]);
  const preview = last ? `${last.senderName}: ${plain(last.preview)}` : null;
  // Two designs of one name are told apart by when each last moved, and its version.
  const told = namesake
    ? [design && design.revision > 0 ? `v${design.revision}` : null, ago(last?.sentAt ?? design?.updatedAt ?? new Date().toISOString())]
        .filter(Boolean)
        .join(" · ")
    : null;
  const subtitle = told
    ? `${told}${preview ? ` · ${preview}` : ""}`
    : preview
      ? preview
    : design && design.revision > 0
      ? `Version ${design.revision}, saved ${ago(design.updatedAt)}`
      : "No messages yet";
  return (
    <li>
      <a className={`design${flash ? " fresh-row" : ""}`} href={href({ page: "design", roomId: chat.roomId })} aria-current={current ? "page" : undefined}>
        <Thumb seed={chat.roomId} />
        <span>
          <b>{chat.name}</b>
          <small title={subtitle}>{subtitle}</small>
        </span>
        {chat.canManage && (
          <button
            type="button"
            className="row-delete"
            aria-label={`Delete ${chat.name}`}
            title="Delete this design"
            onClick={(event) => {
              event.preventDefault();
              event.stopPropagation();
              setDeleting(true);
            }}
          >
            <Trash />
          </button>
        )}
        <span className="marks">
          {!current && workspace.items.hasNewVersion(chat.roomId) && (
            <span className="new-dot" aria-label="New version" title="A new version you haven't seen" />
          )}
          {unread > 0 && (
            <span className="unread" aria-label={`${unread} unread`}>
              {unread}
            </span>
          )}
        </span>
      </a>
      {deleting && <DeleteDesign chat={chat} current={current} onClose={() => setDeleting(false)} />}
    </li>
  );
});

/** Asks before deleting a design: its chat and pages go, for everyone in it. */
const DeleteDesign = observer(function DeleteDesign({ chat, current, onClose }: { chat: ChatSummary; current: boolean; onClose: () => void }) {
  const { workspace } = usePlayground();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await workspace.chats.delete(SERVER_ID, chat.roomId);
      if (current) navigate({ page: "home" });
      onClose();
    } catch (failure) {
      setError(`The design was not deleted: ${describe(failure)}`);
      setBusy(false);
    }
  };
  // Drawn on the page rather than in the sidebar, whose headings style it otherwise.
  return createPortal(
    <Dialog title={`Delete “${chat.name}”?`} onClose={busy ? () => {} : onClose}>
      <p style={{ margin: 0 }}>
        The design, its chat and all its pages are deleted for everyone in it. This can't be undone.
      </p>
      {error && <div className="inline-error">{error}</div>}
      <footer style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
        <button type="button" className="btn ghost" onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn danger" onClick={() => void confirm()} disabled={busy}>
          {busy ? "Deleting…" : "Delete design"}
        </button>
      </footer>
    </Dialog>,
    document.body,
  );
});

/** The designs, newest activity first, a way to start one, and the account. */
export const Sidebar = observer(function Sidebar({ current }: { current: string | null }) {
  const { workspace, session, theme, toggleTheme, signOut } = usePlayground();
  const [creating, setCreating] = useState(false);
  const [menu, setMenu] = useState(false);
  const chats = workspace.chats;
  const totalUnread = [...chats.chats.values()].reduce((sum, chat) => sum + (chat.roomId === current ? 0 : chats.unread(chat.roomId)), 0);
  useEffect(() => {
    document.title = totalUnread > 0 ? `(${totalUnread}) Design playground` : "Design playground";
  }, [totalUnread]);
  const list = [...chats.chats.values()].sort((a, b) =>
    (b.lastMessage?.sentAt ?? "").localeCompare(a.lastMessage?.sentAt ?? ""),
  );
  const loading = chats.serverId === null || (chats.chats.size === 0 && chats.streamState === "connecting" && chats.listError === null);
  return (
    <aside className="side" aria-label="Designs">
      <div className="brand">
        <Logo />
        <span>Playground</span>
      </div>
      <button className="new" onClick={() => setCreating(true)}>
        <Plus />
        <span>New design</span>
      </button>
      <h2>Your designs</h2>
      {chats.listError && <div className="inline-error" style={{ margin: "0 6px" }}>{chats.listError}</div>}
      {chats.streamState === "offline" && chats.serverId !== null && (
        <p className="feed-state" title={chats.streamDetail ?? undefined}>
          Not live: reconnecting to Switch…
        </p>
      )}
      <ul className="designs">
        {loading
          ? [0, 1, 2].map((index) => (
              <li key={index} className="design" aria-hidden="true">
                <span className="skel" style={{ width: 40, height: 30 }} />
                <span style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  <span className="skel" style={{ height: 12, width: "70%" }} />
                  <span className="skel" style={{ height: 10, width: "90%" }} />
                </span>
              </li>
            ))
          : list.length === 0
            ? [
                <li key="none" className="muted" style={{ padding: "4px 6px", fontSize: 12 }}>
                  None yet. Start one and it shows here.
                </li>,
              ]
            : list.map((chat) => (
                <Row
                  key={chat.roomId}
                  chat={chat}
                  current={chat.roomId === current}
                  namesake={list.some((other) => other.roomId !== chat.roomId && other.name.trim().toLowerCase() === chat.name.trim().toLowerCase())}
                />
              ))}
      </ul>
      <div className="me">
        <Avatar name={session.user.name} seed={session.user.id} agent={false} />
        <span>
          <b>{session.user.name}</b>
          <small>{session.workspace?.name}</small>
        </span>
        <button className="icon-btn" onClick={toggleTheme} aria-label="Dark theme" aria-pressed={theme === "dark"} title={theme === "dark" ? "Dark theme on: switch to light" : "Switch to dark theme"}>
          {theme === "dark" ? <Sun /> : <Moon />}
        </button>
        <button className="icon-btn" onClick={() => setMenu((open) => !open)} aria-label="Account menu" title="Account menu" aria-expanded={menu}>
          <More />
        </button>
        {menu && (
          <div className="menu" onMouseLeave={() => setMenu(false)}>
            <button onClick={signOut}>Sign out</button>
          </div>
        )}
      </div>
      {creating && <NewDesignDialog onClose={() => setCreating(false)} />}
    </aside>
  );
});
