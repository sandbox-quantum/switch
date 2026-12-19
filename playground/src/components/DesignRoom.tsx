import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import type { AgentActivity } from "@switch-console/switch-client/stores/chat-activity-store";
import { observer } from "mobx-react-lite";
import { useEffect, useRef, useState } from "react";
import { usePlayground } from "../state/context";
import { SERVER } from "../state/workspace";
import { describe, designs, warn } from "../switch";
import { Avatar } from "../ui/avatar";
import { useNarrow } from "../ui/narrow";
import { Board, type BoardHandle } from "./Board";
import { Composer } from "./Composer";
import { Feed } from "./Feed";
import { InviteDialog } from "./InviteDialog";
import { RoomSettings } from "./RoomSettings";
import { Gear } from "../ui/icons";

const WIDTH_KEY = "playground.chatWidth";
const MIN_CHAT = 340;
const MIN_BOARD = 360;

/** Each agent of the room's activity, held while the room is open. */
function useRoomActivities(chat: ChatSummary): AgentActivity[] {
  const { workspace } = usePlayground();
  const agentIds = chat.agents.map((agent) => agent.id).join("\u0000");
  const [held, setHeld] = useState<AgentActivity[]>([]);
  useEffect(() => {
    if (!agentIds) {
      setHeld([]);
      return;
    }
    const activities = agentIds
      .split("\u0000")
      .map((agentId) => workspace.activities.acquire(SERVER, workspace.identity.tenantId, chat.roomId, agentId));
    setHeld(activities);
    return () => {
      for (const activity of activities) workspace.activities.release(activity);
    };
  }, [workspace, chat.roomId, agentIds]);
  return held;
}

/** The room's people by user id, read again whenever someone joins or leaves. */
function useRoomPeople(chat: ChatSummary): Map<string, string> {
  const [people, setPeople] = useState(new Map<string, string>());
  const key = chat.memberUserIds.join(",");
  useEffect(() => {
    let current = true;
    designs.listChatMembers(chat.roomId).then(
      (members) => {
        if (current) setPeople(new Map(members.map((member) => [member.userId, member.name])));
      },
      (error: unknown) =>
        warn("Could not read who is in a design room; names fall back to their usernames", {
          roomId: chat.roomId,
          error: describe(error),
        }),
    );
    return () => {
      current = false;
    };
  }, [chat.roomId, key]);
  return people;
}

/** One design: the conversation on the left, the design on its board on the right, the split draggable. */
export const DesignRoom = observer(function DesignRoom({ chat }: { chat: ChatSummary }) {
  const { workspace } = usePlayground();
  const timeline = workspace.chats.timelines.get(SERVER, chat.roomId);
  const activities = useRoomActivities(chat);
  const people = useRoomPeople(chat);
  const [inviting, setInviting] = useState(false);
  const [width, setWidth] = useState(() => Number(localStorage.getItem(WIDTH_KEY)) || 440);
  const [dragging, setDragging] = useState(false);
  const narrow = useNarrow();
  const [pane, setPane] = useState<"chat" | "design">("chat");
  const surface = useRef<HTMLElement>(null);
  const board = useRef<BoardHandle>(null);
  const design = workspace.items.design(chat.roomId);
  const routingError = workspace.items.routingErrors.get(chat.roomId);
  const routing = workspace.items.routing.get(chat.roomId);
  // The designer is whoever the room sends messages that name nobody to; inviting another agent never changes it.
  const designer =
    routing?.mode === "one_agent" && routing.agent ? (chat.agents.find((agent) => agent.id === routing.agent!.id) ?? null) : null;
  const designerName = designer ? (designer.displayName ?? designer.name) : null;
  const [settings, setSettings] = useState(false);

  useEffect(() => {
    void workspace.items.loadRouting(chat.roomId);
  }, [workspace, chat.roomId]);
  const revision = design?.revision;
  const shownPage = design?.itemId;
  useEffect(() => {
    if (revision !== undefined) workspace.items.markSeen(chat.roomId);
  }, [workspace, chat.roomId, revision, shownPage]);

  useEffect(() => {
    workspace.chats.setViewing(chat.roomId);
    if (!timeline.loaded && !timeline.loading) void timeline.load();
    return () => workspace.chats.setViewing(null);
  }, [workspace, chat.roomId, timeline]);

  useEffect(() => {
    if (!dragging) return;
    const move = (event: PointerEvent) => {
      const box = surface.current?.getBoundingClientRect();
      if (!box) return;
      const next = Math.min(Math.max(event.clientX - box.left, MIN_CHAT), box.width - MIN_BOARD);
      setWidth(next);
    };
    const up = () => {
      setDragging(false);
      localStorage.setItem(WIDTH_KEY, String(Math.round(width)));
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    return () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
    };
  }, [dragging, width]);

  const mentionPeople = [...people].filter(([userId]) => userId !== workspace.identity.userId).map(([userId, name]) => ({ userId, name }));

  return (
    <section className="surface" ref={surface} style={dragging ? { userSelect: "none", cursor: "col-resize" } : undefined}>
      <div className="chat" style={narrow ? { width: "100%", display: pane === "chat" ? undefined : "none" } : { width, flex: "none" }}>
        <div className="chat-head">
          {narrow && (
            <a className="icon-btn" href="#/" aria-label="Your designs">
              ‹
            </a>
          )}
          <h1 title={chat.name}>{chat.name}</h1>
          <div className="stack" aria-label={`In this design: ${[...people.values(), ...chat.agents.map((agent) => agent.displayName ?? agent.name)].join(", ")}`}>
            {[...people].slice(0, 4).map(([userId, name]) => (
              <Avatar key={userId} name={name} seed={userId} agent={false} size="sm" />
            ))}
            {chat.agents.slice(0, 3).map((agent) => (
              <Avatar key={agent.id} name={agent.displayName ?? agent.name} seed={agent.id} agent iconUrl={agent.iconUrl} size="sm" />
            ))}
          </div>
          <button className="icon-btn" onClick={() => setSettings(true)} aria-label="Room settings" title="Room settings">
            <Gear />
          </button>
          <button className="pill-btn" onClick={() => setInviting(true)}>
            Invite
          </button>
        </div>
        {narrow && (
          <div className="pane-switch seg" role="group" aria-label="Show">
            <button aria-pressed>Chat</button>
            <button aria-pressed={false} onClick={() => setPane("design")}>
              Design{design && design.revision > 0 ? ` · v${design.revision}` : ""}
            </button>
          </div>
        )}
        {routingError && <div className="banner">{routingError}</div>}
        {workspace.items.setupProblems.get(chat.roomId) && <div className="banner">{workspace.items.setupProblems.get(chat.roomId)}</div>}
        {workspace.chats.streamState === "offline" && (
          <div className="banner quiet">Not live: reconnecting to Switch. New messages show once it is back.</div>
        )}
        <Feed
          chat={chat}
          timeline={timeline}
          activities={activities}
          design={design}
          people={people}
          onShowDesign={() => (narrow ? setPane("design") : board.current?.flash())}
        />
        <Composer roomId={chat.roomId} timeline={timeline} agents={chat.agents} people={mentionPeople} designerName={designerName} routingMode={routing?.mode ?? null} />
      </div>
      {!narrow && <div
        className="grip"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize the chat"
        data-dragging={dragging}
        onPointerDown={(event) => {
          event.preventDefault();
          setDragging(true);
        }}
        onDoubleClick={() => {
          setWidth(440);
          localStorage.removeItem(WIDTH_KEY);
        }}
      />}
      {(!narrow || pane === "design") && (
        <Board ref={board} chat={chat} designerId={designer?.id ?? null} onBack={narrow ? () => setPane("chat") : null} />
      )}
      {inviting && <InviteDialog chat={chat} designerId={designer?.id ?? null} onClose={() => setInviting(false)} />}
      {settings && <RoomSettings chat={chat} onClose={() => setSettings(false)} />}
    </section>
  );
});
