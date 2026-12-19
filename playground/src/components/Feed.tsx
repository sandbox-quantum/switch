import type { ChatMessage, ChatSummary } from "@switch-console/switch-client/contracts/chats";
import type { RoomItem } from "@switch-console/switch-client/contracts/items";
import { placeActivity } from "@switch-console/switch-client/model/activity-placement";
import { hiddenStopRows } from "@switch-console/switch-client/model/stop-rows";
import type { AgentActivity } from "@switch-console/switch-client/stores/chat-activity-store";
import type { ChatTimeline } from "@switch-console/switch-client/stores/chat-timeline-store";
import { observer } from "mobx-react-lite";
import { Fragment, type ReactNode, useEffect, useLayoutEffect, useRef } from "react";
import { usePlayground } from "../state/context";
import { Avatar } from "../ui/avatar";
import { MessageText } from "../ui/text";
import { AgentChangeNotice } from "./AgentChangeNotice";
import { ApprovalCard } from "./ApprovalCard";
import { Card } from "./Card";
import { traceShows, WorkTrace } from "./WorkTrace";

const GROUP_MS = 5 * 60_000;

function time(iso: string): string {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function day(iso: string): string {
  const date = new Date(iso);
  const today = new Date();
  const yesterday = new Date(Date.now() - 86_400_000);
  if (date.toDateString() === today.toDateString()) return "Today";
  if (date.toDateString() === yesterday.toDateString()) return "Yesterday";
  return date.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" });
}

function Skeleton() {
  return (
    <>
      {[70, 45, 85].map((width, index) => (
        <div key={index} className="skel-row" aria-hidden="true">
          <span className="skel" style={{ width: 28, height: 28, borderRadius: "50%" }} />
          <span className="lines">
            <span className="skel" style={{ height: 12, width: 120 }} />
            <span className="skel" style={{ height: 12, width: `${width}%` }} />
          </span>
        </div>
      ))}
    </>
  );
}

/**
 * The conversation: messages grouped by sender, room notices as centred
 * notes, each agent's work under the message it answers, requests with their
 * buttons, and the design's latest version where it was published.
 */
export const Feed = observer(function Feed({
  chat,
  timeline,
  activities,
  design,
  people,
  onShowDesign,
}: {
  chat: ChatSummary;
  timeline: ChatTimeline;
  activities: AgentActivity[];
  design: RoomItem | null | undefined;
  /** The room's people by user id, named as they are shown everywhere else. */
  people: ReadonlyMap<string, string>;
  onShowDesign: () => void;
}) {
  const { session, workspace } = usePlayground();
  const scroller = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const seenSeq = useRef<number | null>(null);
  const messages = timeline.messages;
  const placement = placeActivity(messages, activities);
  const hidden = hiddenStopRows(messages);
  const agentById = new Map(chat.agents.map((agent) => [agent.id, agent]));
  const nameOf = (message: ChatMessage): string => {
    const { agentId, userId, name } = message.sender;
    if (agentId) {
      const agent = agentById.get(agentId);
      if (agent) return agent.displayName ?? agent.name;
    }
    if (userId) return people.get(userId) ?? name;
    return name;
  };
  const agentName = (agentId: string) => {
    const agent = agentById.get(agentId);
    return agent ? (agent.displayName ?? agent.name) : "The agent";
  };

  // Newest at the bottom, followed while the reader is at the bottom.
  useLayoutEffect(() => {
    const element = scroller.current;
    if (element && pinned.current) element.scrollTop = element.scrollHeight;
  });
  const newest = timeline.newestSeq;
  useEffect(() => {
    if (newest !== null) workspace.chats.read(chat.roomId, newest);
  }, [workspace, chat.roomId, newest]);
  const arrivedAfter = seenSeq.current;
  useEffect(() => {
    if (timeline.loaded) seenSeq.current = newest;
  }, [timeline.loaded, newest]);

  const publishedAnchor =
    design && design.revision > 0
      ? (messages.filter((message) => Date.parse(message.sentAt) <= Date.parse(design.updatedAt)).at(-1)?.messageId ?? null)
      : null;
  const published = design && design.revision > 0 && (
    <div className="pub">
      <span className="v-chip">v{design.revision}</span>
      <span>
        <b>Published</b> <small>{time(design.updatedAt)}</small>
      </span>
      <button className="btn link" onClick={onShowDesign}>
        Show
      </button>
    </div>
  );

  /** Each agent-change notice's latest state, from Switch's answers under it, which are not shown themselves. */
  const settledOf = new Map(
    messages.flatMap((message) => (message.agentChangeSettled ? [[message.agentChangeSettled.noticeId, message.agentChangeSettled] as const] : [])),
  );
  /** What the chat draws elsewhere: Switch's answers to a notice, presses that became messages, the commands its buttons send. */
  const drawnElsewhere = (message: ChatMessage) =>
    message.agentChangeSettled !== null ||
    message.uiPress !== null ||
    (message.sender.kind === "human" && /^!agent-change\s/.test(message.body));

  /** An agent's turns and requests, drawn under whichever row stands for that agent. */
  const work = (
    blocks: ReturnType<typeof placement.blocksByAnchor.get> & object,
    requests: ReturnType<typeof placement.requestsByAnchor.get> & object,
  ) => (
    <>
      {blocks.map(({ activity, turn, last }) => (
        <WorkTrace
          key={`${activity.agentId}:${turn.turnId}`}
          activity={activity}
          turn={turn}
          last={last}
          agentName={agentName(activity.agentId)}
          requests={last ? (placement.blockRequests.get(`${activity.agentId}:${turn.turnId}`) ?? []) : []}
          design={design}
          posted={messages.some(
            (each) => each.sender.agentId === activity.agentId && Date.parse(each.sentAt) >= Date.parse(turn.startedAt),
          )}
        />
      ))}
      {requests.flatMap(({ activity, requests: asked }) =>
        asked.map((request) => (
          <ApprovalCard key={request.requestId} activity={activity} approval={request} agentName={agentName(activity.agentId)} />
        )),
      )}
    </>
  );

  const running = (turn: { status: string }) => turn.status === "running" || turn.status === "queued";
  const lastHumanSeq = messages.filter((each) => each.sender.kind === "human").at(-1)?.seq ?? -1;
  const writtenAfter = (message: ChatMessage) => lastHumanSeq > message.seq;
  const deferred: typeof placement.blocksByAnchor extends Map<string, infer V> ? V : never = [];
  /**
   * The messages sent into a turn already running, by message, with the agent
   * they reached: only while that turn still runs, or when it went on working
   * after the message; one steered into a turn that was already wrapping up
   * reached nothing of it.
   */
  const steered = new Map<string, string>();
  for (const activity of activities) {
    const items = [...activity.items.values()];
    for (const item of items) {
      if (item.kind !== "user-message" || item.delivery !== "steered" || !item.messageId) continue;
      const sameTurn = items.filter((each) => each.turnId === item.turnId);
      const stillRunning = sameTurn.some((each) => each.kind === "turn" && running(each));
      const workedAfter = sameTurn.some(
        (each) => (each.kind === "assistant-message" || each.kind === "tool-activity") && Date.parse(each.occurredAt) > Date.parse(item.occurredAt),
      );
      if (stillRunning || workedAfter) steered.set(item.messageId, activity.agentId);
    }
  }

  const rows: ReactNode[] = [];
  let previous: ChatMessage | null = null;
  let lastDay: string | null = null;
  for (const message of messages) {
    if (placement.foldedNotices.has(message.messageId) || hidden.has(message.messageId) || drawnElsewhere(message)) continue;
    const thisDay = day(message.sentAt);
    if (thisDay !== lastDay) {
      rows.push(
        <div key={`day-${message.messageId}`} className="day">
          {thisDay}
        </div>,
      );
      lastDay = thisDay;
      previous = null;
    }
    const placed = placement.blocksByAnchor.get(message.messageId) ?? [];
    // A turn still running when someone wrote again shows under the newest
    // message, so the work the message steered is where the person looks.
    const blocks = placed.filter((each) => {
      const moves = each.last && running(each.turn) && writtenAfter(message);
      if (moves) deferred.push(each);
      return !moves;
    });
    const requests = placement.requestsByAnchor.get(message.messageId) ?? [];
    const pub = message.messageId === publishedAnchor ? published : null;
    const mine = (each: { activity: AgentActivity }) => each.activity.agentId === message.sender.agentId;
    const ownBlocks = blocks.filter(mine);
    const postedSince = (agentId: string, turn: { startedAt: string }) =>
      messages.some((each) => each.sender.agentId === agentId && Date.parse(each.sentAt) >= Date.parse(turn.startedAt));
    const otherBlocks = blocks.filter(
      (each) =>
        !mine(each) &&
        traceShows(
          each.turn,
          each.last,
          each.last ? (placement.blockRequests.get(`${each.activity.agentId}:${each.turn.turnId}`) ?? []) : [],
          postedSince(each.activity.agentId, each.turn),
        ),
    );
    const ownRequests = requests.filter(mine);
    const otherRequests = requests.filter((each) => !mine(each));
    if (message.sender.kind === "system" && message.agentChange) {
      rows.push(
        <AgentChangeNotice key={message.messageId} message={message} settled={settledOf.get(message.messageId) ?? null} timeline={timeline} />,
      );
      previous = null;
      continue;
    }
    if (message.sender.kind === "system") {
      rows.push(
        <div key={message.messageId} className="note">
          <MessageText body={message.body} mentions={[]} />
        </div>,
      );
      previous = null;
      if (pub) rows.push(<Fragment key={`pub-${message.messageId}`}>{pub}</Fragment>);
      continue;
    }
    const grouped =
      previous !== null &&
      previous.sender.clientId === message.sender.clientId &&
      Date.parse(message.sentAt) - Date.parse(previous.sentAt) < GROUP_MS;
    const isAgent = message.sender.kind === "agent";
    const own = message.sender.userId === session.user.id;
    const agent = message.sender.agentId ? agentById.get(message.sender.agentId) : undefined;
    const name = nameOf(message);
    const arrived = arrivedAfter !== null && message.seq > arrivedAfter && !own;
    rows.push(
      <article key={message.messageId} className={`msg${own ? " own" : ""}${arrived ? " arrive" : ""}`}>
        {grouped ? <span /> : <Avatar name={name} seed={message.sender.agentId ?? message.sender.userId ?? message.sender.clientId} agent={isAgent} iconUrl={agent?.iconUrl} />}
        <div className="msg-body">
          {!grouped && (
            <header>
              <b>{name}</b>
              {isAgent && <span className="tag">agent</span>}
              <time dateTime={message.sentAt}>{time(message.sentAt)}</time>
            </header>
          )}
          {message.body.trim() && <MessageText body={message.body} mentions={message.mentions} />}
          {steered.has(message.messageId) && (
            <span className="steered">Sent to {agentName(steered.get(message.messageId)!)} while it works</span>
          )}
          {message.ui && <Card message={message} timeline={timeline} />}
          {message.attachments.length > 0 && (
            <div className="attach">
              {message.attachments.map((attachment) => (
                <span key={attachment.uri}>{attachment.filename}</span>
              ))}
            </div>
          )}
          {work(ownBlocks, ownRequests)}
          {pub}
        </div>
      </article>,
    );
    // Any other agent's work on this message shows as that agent's own row,
    // with its avatar, so it is always clear which agent is doing what.
    for (const agentId of new Set([...otherBlocks.map(({ activity }) => activity.agentId), ...otherRequests.map(({ activity }) => activity.agentId)])) {
      const worker = agentById.get(agentId);
      const workerName = agentName(agentId);
      rows.push(
        <article key={`${message.messageId}:work:${agentId}`} className="msg agent-work">
          <Avatar name={workerName} seed={agentId} agent iconUrl={worker?.iconUrl} />
          <div className="msg-body">
            <header>
              <b>{workerName}</b>
              <span className="tag">agent</span>
            </header>
            {work(
              otherBlocks.filter(({ activity }) => activity.agentId === agentId),
              otherRequests.filter(({ activity }) => activity.agentId === agentId),
            )}
          </div>
        </article>,
      );
    }
    previous = blocks.length > 0 || requests.length > 0 || pub ? null : message;
  }

  for (const agentId of new Set(deferred.map(({ activity }) => activity.agentId))) {
    const worker = agentById.get(agentId);
    const workerName = agentName(agentId);
    rows.push(
      <article key={`now:${agentId}`} className="msg agent-work">
        <Avatar name={workerName} seed={agentId} agent iconUrl={worker?.iconUrl} />
        <div className="msg-body">
          <header>
            <b>{workerName}</b>
            <span className="tag">agent</span>
          </header>
          {work(
            deferred.filter(({ activity }) => activity.agentId === agentId),
            [],
          )}
        </div>
      </article>,
    );
  }

  return (
    <div
      className="feed"
      ref={scroller}
      onScroll={(event) => {
        const element = event.currentTarget;
        pinned.current = element.scrollHeight - element.scrollTop - element.clientHeight < 80;
      }}
    >
      {timeline.hasMore && (
        <button className="btn ghost older" disabled={timeline.loading} onClick={() => void timeline.loadOlder()}>
          {timeline.loading ? "Loading…" : "Show earlier messages"}
        </button>
      )}
      {!timeline.loaded && timeline.loading && <Skeleton />}
      {timeline.loadError && (
        <div className="inline-error">
          Messages could not be loaded: {timeline.loadError}{" "}
          <button className="btn link" onClick={() => timeline.retryLoad()}>
            Try again
          </button>
        </div>
      )}
      {timeline.loaded && messages.length === 0 && timeline.pending.length === 0 && (
        <div className="note" style={{ marginTop: "auto", marginBottom: "auto" }}>
          Tell the designer what to make. It builds the page and shows it on the right.
        </div>
      )}
      {rows}
      {!publishedAnchor && published && messages.length === 0 && published}
      {timeline.pending.map((pending) => (
        <article key={pending.requestId} className={`msg own${pending.state === "sending" ? " pending" : ""}`}>
          <Avatar name={session.user.name} seed={session.user.id} agent={false} />
          <div className="msg-body">
            <header>
              <b>{session.user.name}</b>
              <time>{pending.state === "sending" ? "sending…" : ""}</time>
            </header>
            <MessageText body={pending.body} mentions={pending.mentionSpans} />
            {pending.state !== "sending" && (
              <div className="failed-send">
                Not sent{pending.error ? `: ${pending.error}` : "."}
                <button className="btn link" onClick={() => timeline.retry(pending.requestId)}>
                  Retry
                </button>
                {!pending.uncertain && (
                  <button className="btn link" onClick={() => timeline.discard(pending.requestId)}>
                    Discard
                  </button>
                )}
              </div>
            )}
          </div>
        </article>
      ))}
    </div>
  );
});
