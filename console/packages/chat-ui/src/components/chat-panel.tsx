import { ArrowLeft, Lock, SearchX, UserPlus, X } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { SERVER_TOO_OLD_FOR_ACTIVITY } from '../contracts/activity';
import type { ChatMessage, ChatSummary } from '../contracts/chats';
import { useChatHost } from '../host';
import { readThroughSeq } from '../model/read-progress';
import { Button } from '../primitives/button';
import type { AgentActivity } from '../stores/chat-activity-store';
import type { ChatTimeline } from '../stores/chat-timeline-store';
import {
  MessageScroller,
  MessageScrollerButton,
  MessageScrollerContent,
  MessageScrollerViewport,
  useMessageScroller,
} from '../ui/message-scroller';
import { ChatComposer } from './chat-composer';
import { Entrance, TypedEntranceSaid, useChatEntrance, useEntranceHeld } from './chat-entrance';
import { ChatTimelineView } from './chat-timeline';

/** How often the session behind each agent is looked up again while the chat is open. */
const RESOLVE_MS = 15_000;
/** How often a running turn's reasoning is read from a local or SSH host. */
const REASONING_MS = 1500;

/** One activity per agent in the chat, held while the chat is on screen. */
export function useAgentActivities(
  serverId: string,
  chat: ChatSummary | undefined
): AgentActivity[] {
  const { chats: chatsStore, activities: agentActivities } = useChatHost();
  const tenantId = chatsStore.tenantId;
  const agentIds = (chat?.agents ?? []).map((agent) => agent.id).join('\u0000');
  const roomId = chat?.roomId ?? null;
  const [activities, setActivities] = useState<AgentActivity[]>([]);
  useEffect(() => {
    if (!roomId || !agentIds) {
      setActivities([]);
      return;
    }
    const held = agentIds
      .split('\u0000')
      .map((agentId) => agentActivities.acquire(serverId, tenantId, roomId, agentId));
    setActivities(held);
    const timer = setInterval(() => {
      for (const activity of held) void activity.resolve();
    }, RESOLVE_MS);
    return () => {
      clearInterval(timer);
      for (const activity of held) agentActivities.release(activity);
    };
  }, [agentActivities, serverId, tenantId, roomId, agentIds]);
  return activities;
}

const Notice = ({ icon, title, body }: { icon: React.ReactNode; title: string; body: string }) => (
  <div className="flex h-full flex-col items-center justify-center gap-2 p-8 text-center">
    {icon}
    <p className="text-sm font-medium">{title}</p>
    <p className="max-w-sm text-sm text-foreground-muted">{body}</p>
  </div>
);

/**
 * A chat: the room's messages from Switch, kept live, with each agent's
 * activity from Switch's activity feed joined under the messages that
 * started it, and a composer that posts to the
 * room.
 */
export const ChatPanel = observer(function ChatPanel({
  serverId,
  roomId,
  afterMessages,
}: {
  serverId: string;
  roomId: string;
  /** Drawn under the conversation, as switch-buddy's setup cards. */
  afterMessages?: ReactNode;
}) {
  const host = useChatHost();
  const chatsStore = host.chats;
  const timeline = chatsStore.timelines.get(serverId, roomId);
  const chat = chatsStore.chat(roomId);
  const unsaved = host.unsavedChat(roomId);
  // An unsaved chat has no summary yet; its agent is known from the agent's other chats, if any.
  const agents =
    chat?.agents ??
    (unsaved
      ? chatsStore
          .chatsOfAgent(unsaved.agentId)
          .flatMap((each) => each.agents)
          .filter((agent) => agent.id === unsaved.agentId)
          .slice(0, 1)
      : []);
  const activities = useAgentActivities(serverId, chat);
  const people = host.useChatPeople(serverId, chat);
  const [replyTo, setReplyTo] = useState<ChatMessage | null>(null);
  const [openThreadRootId, setOpenThreadRootId] = useState<string | null>(null);
  const [threadMessages, setThreadMessages] = useState<ChatMessage[]>([]);
  const [threadLoading, setThreadLoading] = useState(false);
  const [panelWidth, setPanelWidth] = useState<number>(960);
  const lost = timeline.accessLost || chatsStore.removed.has(roomId);
  const entrance = useChatEntrance(roomId);
  const held = useEntranceHeld();
  const [typedSaid, setTypedSaid] = useState(false);
  const onTypedSaid = useCallback(() => setTypedSaid(true), []);

  // Reset open thread state whenever switching rooms so threads never bleed across rooms.
  useEffect(() => {
    setOpenThreadRootId(null);
    setThreadMessages([]);
    setReplyTo(null);
  }, [roomId]);

  // Hydrate full thread history whenever a thread is opened.
  useEffect(() => {
    if (!openThreadRootId) {
      setThreadMessages([]);
      setThreadLoading(false);
      return;
    }
    let cancelled = false;
    setThreadLoading(true);
    void timeline
      .loadThread(openThreadRootId)
      .then((loaded) => {
        if (!cancelled) setThreadMessages(loaded);
      })
      .catch(() => {
        // Live timeline replies still render even if historical thread fetch fails.
      })
      .finally(() => {
        if (!cancelled) setThreadLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [timeline, openThreadRootId]);

  const handleOpenThread = useCallback((rootMessage: ChatMessage) => {
    setReplyTo(null);
    setOpenThreadRootId(rootMessage.messageId);
  }, []);
  // What is under a typed first message waits for it to be said; with no
  // first agent message loaded to type, it comes as usual.
  const typing =
    entrance.typed &&
    !typedSaid &&
    !timeline.hasMore &&
    timeline.messages.some((message) => message.sender.kind === 'agent');

  useEffect(() => {
    if (!timeline.loaded && !lost && !timeline.notMember && !timeline.notFound)
      void timeline.load();
  }, [timeline, lost, timeline.notMember, timeline.notFound]);
  const panel = useRef<HTMLDivElement>(null);
  const shown = useShown(panel, lost || timeline.notMember || timeline.notFound);

  // Measure the chat panel width to adapt the Thread Drawer:
  // >= 860px -> side-by-side split pane (Switch Rooms); < 860px -> clean slide-over (Sandbox beside Buddy).
  useEffect(() => {
    const el = panel.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const update = () => {
      const w = el.getBoundingClientRect().width;
      if (w > 0) setPanelWidth(w);
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Escape closes the open thread drawer cleanly.
  useEffect(() => {
    if (!openThreadRootId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented && !host.isModalOpen()) {
        setOpenThreadRootId(null);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [openThreadRootId, host]);

  // Reasoning lives only on a local or SSH host and is read while a turn runs,
  // and whenever the joined turns change.
  const working = activities.some((activity) => activity.working);
  const turnIdsKey = activities
    .map((activity) => [...activity.turns().values()].map((turn) => turn.turnId).join(','))
    .join('|');
  const activeTurnsKey = activities
    .map((activity) =>
      [...activity.turns().values()]
        .filter((turn) => turn.status === 'running' || turn.status === 'queued')
        .map((turn) => turn.turnId)
        .join(',')
    )
    .join('|');
  // The answer carries tool output too, so a tick reads only the turns still
  // running; every turn is read again whenever the set of running turns changes.
  useEffect(() => {
    const read = (activeOnly: boolean) => {
      for (const activity of activities) {
        const turns = [...activity.turns().values()].filter(
          (turn) => !activeOnly || turn.status === 'running' || turn.status === 'queued'
        );
        void activity.readReasoning(turns.slice(-20));
      }
    };
    read(false);
    if (!working) return;
    const timer = setInterval(() => read(true), REASONING_MS);
    return () => clearInterval(timer);
  }, [activities, working, turnIdsKey, activeTurnsKey]);

  const composerDisabled =
    chatsStore.streamState === 'offline' && !timeline.loaded
      ? 'Switch cannot be reached right now.'
      : null;

  if (lost)
    return (
      <Notice
        icon={<Lock className="size-5 text-foreground-muted" />}
        title="You no longer have access to this chat"
        body="You were removed from it, left it, or lost your role in this workspace. Its messages are no longer shown here."
      />
    );
  if (timeline.notFound)
    return (
      <Notice
        icon={<SearchX className="size-5 text-foreground-muted" />}
        title="This chat isn't available"
        body="It may have been deleted, or you may not be in it."
      />
    );
  if (timeline.notMember)
    return (
      <Notice
        icon={<UserPlus className="size-5 text-foreground-muted" />}
        title="You are not in this chat"
        body="Ask the room owner to invite you. Being able to see a room does not let you read its conversation."
      />
    );

  const isSlideOverThread = panelWidth < 860;
  const openThreadRoot = openThreadRootId ? (timeline.byId(openThreadRootId) ?? null) : null;
  const mentionablePeople = people.members.filter((person) => person.userId !== chatsStore.userId);
  const roomDisplayName = chat?.name ?? 'room';

  return (
    <div
      ref={panel}
      data-chat-panel
      className="relative flex h-full min-h-0 flex-row bg-background text-foreground"
    >
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {timeline.loadError && (
          <div
            role="alert"
            className="flex items-center justify-between gap-3 bg-background-1 px-5 py-2 text-sm"
          >
            <span>{timeline.loadError}</span>
            <Button size="sm" variant="outline" onClick={() => timeline.retryLoad()}>
              Try again
            </Button>
          </div>
        )}
        <MessageScroller className="min-h-0 flex-1">
          <MessageScrollerViewport>
            <MessageScrollerContent className="mx-auto w-full max-w-[860px] gap-0 px-5 py-6">
              {!timeline.loaded && timeline.loading ? (
                <p className="text-sm text-foreground-muted">Loading the conversation…</p>
              ) : (
                <TypedEntranceSaid.Provider value={onTypedSaid}>
                  <ChatTimelineView
                    serverId={serverId}
                    timeline={timeline}
                    agents={agents}
                    people={people.known}
                    activities={activities}
                    onReply={setReplyTo}
                    onOpenThread={handleOpenThread}
                    activeThreadRootId={openThreadRootId}
                    entrance={entrance}
                    disabled={composerDisabled !== null}
                    direct={chat ? chat.channelType === 'direct' : unsaved !== undefined}
                  />
                </TypedEntranceSaid.Provider>
              )}
              {/* Under the first message, it comes in just after it. */}
              {timeline.loaded && !typing && !(held && entrance.firstAgent) && (
                <Entrance play={entrance.firstAgent} order={entrance.typed ? 0 : 1}>
                  {afterMessages}
                </Entrance>
              )}
              {timeline.loaded && timeline.messages.length === 0 && timeline.pending.length === 0 && (
                <p className="mt-10 text-center text-sm text-foreground-muted">
                  No messages yet. Say what you need below.
                </p>
              )}
            </MessageScrollerContent>
          </MessageScrollerViewport>
          <div
            aria-hidden
            className="pointer-events-none absolute inset-x-0 bottom-0 h-6 bg-linear-to-t from-background to-transparent"
          />
          <MessageScrollerButton className="absolute bottom-3 left-1/2 -translate-x-1/2" />
          <FollowOwnSends timeline={timeline} />
          <ReadWhileFollowing roomId={roomId} timeline={timeline} shown={shown} />
        </MessageScroller>
        <ActivityUnavailable serverId={serverId} activities={activities} />
        <ChatComposer
          serverId={serverId}
          timeline={timeline}
          agents={agents}
          // Everyone but the viewer can be mentioned from here.
          people={mentionablePeople}
          groupName={chat && chat.channelType !== 'direct' ? chat.name : null}
          activities={activities}
          replyTo={replyTo}
          onClearReply={() => setReplyTo(null)}
          disabled={composerDisabled}
        />
      </div>

      {openThreadRootId && (
        <aside
          data-thread-drawer
          aria-label="Thread"
          className={
            isSlideOverThread
              ? 'absolute inset-0 z-20 flex min-h-0 flex-col bg-background'
              : 'flex min-h-0 w-[380px] shrink-0 flex-col border-l border-border bg-background'
          }
        >
          <div className="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-border px-3.5">
            {isSlideOverThread ? (
              <button
                type="button"
                onClick={() => setOpenThreadRootId(null)}
                className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium text-foreground hover:bg-background-1"
              >
                <ArrowLeft className="size-3.5" />
                <span className="truncate">{roomDisplayName}</span>
              </button>
            ) : (
              <div className="flex min-w-0 items-baseline gap-2">
                <span className="text-sm font-semibold text-foreground">Thread</span>
                <span className="truncate text-xs text-foreground-muted">{roomDisplayName}</span>
              </div>
            )}
            <button
              type="button"
              onClick={() => setOpenThreadRootId(null)}
              aria-label="Close thread"
              title="Close thread (Esc)"
              className="flex size-7 items-center justify-center rounded-md text-foreground-muted hover:bg-background-1 hover:text-foreground"
            >
              <X className="size-4" />
            </button>
          </div>

          <MessageScroller className="min-h-0 flex-1">
            <MessageScrollerViewport>
              <MessageScrollerContent className="w-full gap-0 px-4 py-4">
                {threadLoading && !openThreadRoot && threadMessages.length === 0 ? (
                  <p className="text-xs text-foreground-muted">Loading thread…</p>
                ) : (
                  <ChatTimelineView
                    serverId={serverId}
                    timeline={timeline}
                    agents={agents}
                    people={people.known}
                    activities={activities}
                    onReply={() => {}}
                    threadRootId={openThreadRootId}
                    extraMessages={threadMessages}
                    entrance={{ firstOwn: false, firstAgent: false, typed: false }}
                    disabled={composerDisabled !== null}
                    direct={chat ? chat.channelType === 'direct' : unsaved !== undefined}
                  />
                )}
              </MessageScrollerContent>
            </MessageScrollerViewport>
            <FollowOwnSends timeline={timeline} />
          </MessageScroller>

          <div className="border-t border-border pt-2">
            <ChatComposer
              serverId={serverId}
              timeline={timeline}
              agents={agents}
              people={mentionablePeople}
              groupName={chat && chat.channelType !== 'direct' ? chat.name : null}
              activities={activities}
              replyTo={null}
              onClearReply={() => {}}
              threadRootId={openThreadRootId}
              disabled={composerDisabled}
            />
          </div>
        </aside>
      )}
    </div>
  );
});

/** Whether the conversation is on screen in a focused window; a hidden tab or a background window is not. */
function useShown(panel: React.RefObject<HTMLDivElement | null>, hidden: boolean): boolean {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    const update = () =>
      setShown(
        !hidden &&
          document.visibilityState === 'visible' &&
          document.hasFocus() &&
          (panel.current?.checkVisibility() ?? false)
      );
    update();
    document.addEventListener('visibilitychange', update);
    window.addEventListener('focus', update);
    window.addEventListener('blur', update);
    return () => {
      document.removeEventListener('visibilitychange', update);
      window.removeEventListener('focus', update);
      window.removeEventListener('blur', update);
    };
  }, [panel, hidden]);
  return shown;
}

/**
 * While the conversation is on screen and followed at the bottom, it is the
 * chat being read: its new messages do not count as unread, and it is marked
 * read through the last one. Scrolled up, arrivals count until the reader
 * comes back down.
 */
const ReadWhileFollowing = observer(function ReadWhileFollowing({
  roomId,
  timeline,
  shown,
}: {
  roomId: string;
  timeline: ChatTimeline;
  shown: boolean;
}) {
  const { chats: chatsStore } = useChatHost();
  const { isAtBottom } = useMessageScroller();
  const reading = shown && isAtBottom;
  const seq = readThroughSeq({
    shown,
    atBottom: isAtBottom,
    lastSeq: timeline.loaded ? (timeline.messages.at(-1)?.seq ?? null) : null,
  });
  useEffect(() => {
    if (!reading) return;
    chatsStore.setViewing(roomId);
    return () => {
      if (chatsStore.viewing === roomId) chatsStore.setViewing(null);
    };
  }, [chatsStore, reading, roomId]);
  useEffect(() => {
    if (seq !== null) chatsStore.read(roomId, seq);
  }, [chatsStore, roomId, seq]);
  return null;
});

/**
 * Sending from here jumps to the end and resumes following, wherever the
 * reader had scrolled to: what they just sent is what they want to see.
 */
const FollowOwnSends = observer(function FollowOwnSends({ timeline }: { timeline: ChatTimeline }) {
  const { scrollToEnd } = useMessageScroller();
  const latest = timeline.pending.at(-1)?.requestId ?? null;
  const seen = useRef(latest);
  useEffect(() => {
    if (latest === null || latest === seen.current) return;
    seen.current = latest;
    scrollToEnd();
  }, [latest, scrollToEnd]);
  return null;
});

/**
 * Why an agent's activity may be missing or stale: the live activity feed is
 * down, or a snapshot read or host lookup failed.
 */
const ActivityUnavailable = observer(function ActivityUnavailable({
  serverId,
  activities,
}: {
  serverId: string;
  activities: AgentActivity[];
}) {
  const { activities: agentActivities } = useChatHost();
  const feedDown = activities.length > 0 && agentActivities.feedDown.has(serverId);
  const tooOld = agentActivities.feedDown.get(serverId) === SERVER_TOO_OLD_FOR_ACTIVITY;
  const notes = activities.flatMap((activity) =>
    [activity.feedError, activity.resolveError, activity.reasoningError].filter(
      (note) => note !== null
    )
  );
  const unique = [...new Set(notes)].filter(
    (note) => !(feedDown && tooOld && note === SERVER_TOO_OLD_FOR_ACTIVITY)
  );
  return (
    <>
      {feedDown && (
        <p
          role="status"
          title={agentActivities.feedDown.get(serverId) ?? undefined}
          className="mx-auto w-full max-w-[860px] px-5 pb-1 text-xs text-foreground-warning"
        >
          {tooOld
            ? SERVER_TOO_OLD_FOR_ACTIVITY
            : 'Live activity is reconnecting — progress may be stale.'}
        </p>
      )}
      {unique.length > 0 && (
        <p
          role="alert"
          className="mx-auto w-full max-w-[860px] px-5 pb-1 text-xs text-foreground-destructive"
        >
          {unique.join(' ')}
        </p>
      )}
    </>
  );
});
