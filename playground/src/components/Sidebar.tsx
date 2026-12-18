import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { observer } from "mobx-react-lite";
import { useEffect, useRef, useState } from "react";
import { href } from "../route";
import { usePlayground } from "../state/context";
import { Avatar, colourOf } from "../ui/avatar";
import { Logo, Moon, More, Plus, Sun } from "../ui/icons";
import { NewDesignDialog } from "./NewDesignDialog";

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

const Row = observer(function Row({ chat, current }: { chat: ChatSummary; current: boolean }) {
  const { workspace } = usePlayground();
  const unread = current ? 0 : workspace.chats.unread(chat.roomId);
  const design = workspace.items.designs.get(chat.roomId);
  const last = chat.lastMessage;
  const seq = last?.seq ?? 0;
  const seen = useRef(seq);
  const [flash, setFlash] = useState(false);
  useEffect(() => {
    if (seq > seen.current && !current) {
      setFlash(true);
      const timer = setTimeout(() => setFlash(false), 1600);
      seen.current = seq;
      return () => clearTimeout(timer);
    }
    seen.current = seq;
  }, [seq, current]);
  const subtitle = last
    ? `${last.senderName}: ${last.preview}`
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
        {unread > 0 && <span className="unread">{unread}</span>}
      </a>
    </li>
  );
});

/** The designs, newest activity first, a way to start one, and the account. */
export const Sidebar = observer(function Sidebar({ current }: { current: string | null }) {
  const { workspace, session, theme, toggleTheme, signOut } = usePlayground();
  const [creating, setCreating] = useState(false);
  const [menu, setMenu] = useState(false);
  const chats = workspace.chats;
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
            : list.map((chat) => <Row key={chat.roomId} chat={chat} current={chat.roomId === current} />)}
      </ul>
      <div className="me">
        <Avatar name={session.user.name} seed={session.user.id} agent={false} />
        <span>
          <b>{session.user.name}</b>
          <small>{session.workspace?.name}</small>
        </span>
        <button className="icon-btn" onClick={toggleTheme} aria-label={theme === "dark" ? "Switch to light" : "Switch to dark"} title={theme === "dark" ? "Light theme" : "Dark theme"}>
          {theme === "dark" ? <Sun /> : <Moon />}
        </button>
        <button className="icon-btn" onClick={() => setMenu((open) => !open)} aria-label="Account" aria-expanded={menu}>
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
