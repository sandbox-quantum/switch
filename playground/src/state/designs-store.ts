import { ChatActivityStream } from "@switch-console/switch-client/client/activity-stream";
import { ChatStream, defaultBackoffMs } from "@switch-console/switch-client/client/chat-stream";
import {
  activityEventsPath,
  chatEventsPath,
} from "@switch-console/switch-client/client/chats-client";
import type { ChatActivityItem } from "@switch-console/switch-client/contracts/activity";
import type {
  ChatMessage,
  ChatStreamState,
  ChatSummary,
} from "@switch-console/switch-client/contracts/chats";
import { DESIGN_ROOM_KIND } from "../config";
import { call, describe, designs, isUnauthorized, warn } from "../switch";

const PAGE = 50;

export type RoomHistory = {
  messages: ChatMessage[];
  /** Older messages exist that are not loaded yet. */
  hasMore: boolean;
  loading: boolean;
  error: string | null;
};

export type Snapshot = {
  version: number;
  chats: ChatSummary[] | null;
  listError: string | null;
  stream: { state: ChatStreamState; detail: string | null };
  rooms: ReadonlyMap<string, RoomHistory>;
  activity: ReadonlyMap<string, ReadonlyMap<string, ChatActivityItem>>;
  /** Each open room's people, by user id: the names they are shown by. */
  people: ReadonlyMap<string, ReadonlyMap<string, string>>;
};

const setTimer = (fn: () => void, ms: number) => {
  const timer = setTimeout(fn, ms);
  return () => clearTimeout(timer);
};

function bySeq(messages: Iterable<ChatMessage>): ChatMessage[] {
  const unique = new Map<string, ChatMessage>();
  for (const message of messages) unique.set(message.messageId, message);
  return [...unique.values()].sort((a, b) => a.seq - b.seq);
}

function activityKey(item: ChatActivityItem): string {
  return `${item.agentId}:${item.sessionId}:${item.turnId}:${item.itemId}`;
}

/**
 * The person's design rooms and what is open of them, kept live from Switch's
 * two streams. Everything comes through the client library; this only holds
 * it for the screens.
 */
export class DesignsStore {
  private listeners = new Set<() => void>();
  private chats = new Map<string, ChatSummary>();
  private listed = false;
  private listError: string | null = null;
  private rooms = new Map<string, RoomHistory>();
  /** Messages the stream delivered for rooms whose history is loading. */
  private early = new Map<string, ChatMessage[]>();
  private activity = new Map<string, Map<string, ChatActivityItem>>();
  private people = new Map<string, Map<string, string>>();
  private peopleLoading = new Set<string>();
  private snapshot: Snapshot;
  private readonly chatStream: ChatStream;
  private readonly activityStream: ChatActivityStream;

  constructor() {
    this.chatStream = new ChatStream({
      listChats: async () => {
        try {
          const list = await designs.listChats();
          this.chats = new Map(list.map((chat) => [chat.roomId, chat]));
          this.listed = true;
          this.listError = null;
          this.publish();
          return list;
        } catch (error) {
          this.listError = describe(error);
          this.publish();
          throw error;
        }
      },
      open: (after, signal) => call(chatEventsPath(after, DESIGN_ROOM_KIND), { signal }),
      isUnauthorized,
      backoffMs: defaultBackoffMs,
      setTimer,
      warn,
      sink: {
        message: (message) => this.onMessage(message),
        summary: (chat) => {
          this.chats.set(chat.roomId, chat);
          this.publish();
        },
        removed: (roomId) => {
          this.chats.delete(roomId);
          this.publish();
        },
        state: () => this.publish(),
      },
    });
    this.activityStream = new ChatActivityStream({
      open: (signal) => call(activityEventsPath(DESIGN_ROOM_KIND), { signal }),
      isUnauthorized,
      backoffMs: defaultBackoffMs,
      setTimer,
      warn,
      sink: {
        activity: (item) => this.onActivity(item),
        approval: () => {},
        resync: () => {
          for (const roomId of this.rooms.keys()) void this.loadActivity(roomId);
        },
        state: () => {},
      },
    });
    this.snapshot = this.build();
  }

  start(): void {
    this.chatStream.start();
    this.activityStream.start();
  }

  stop(): void {
    this.chatStream.stop();
    this.activityStream.stop();
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getSnapshot = (): Snapshot => this.snapshot;

  /** What a send answered: shown at once, before the stream echoes it. */
  sent(roomId: string, messages: ChatMessage[]): void {
    const room = this.rooms.get(roomId);
    if (room === undefined) return;
    this.rooms.set(roomId, { ...room, messages: bySeq([...room.messages, ...messages]) });
    this.publish();
  }

  /** A room made or changed here, shown before the stream says so. */
  changed(chat: ChatSummary): void {
    this.chats.set(chat.roomId, chat);
    this.publish();
  }

  /** Loads a room's newest messages and its agents' activity, once. */
  async openRoom(roomId: string): Promise<void> {
    if (this.rooms.has(roomId)) return;
    this.rooms.set(roomId, { messages: [], hasMore: false, loading: true, error: null });
    this.publish();
    await Promise.all([
      this.loadPage(roomId, null),
      this.loadActivity(roomId),
      this.loadPeople(roomId),
    ]);
  }

  /** Reads a room's people again, after someone joined it. */
  async loadPeople(roomId: string): Promise<void> {
    if (this.peopleLoading.has(roomId)) return;
    this.peopleLoading.add(roomId);
    try {
      const members = await designs.listChatMembers(roomId);
      this.people.set(roomId, new Map(members.map((member) => [member.userId, member.name])));
      this.publish();
    } catch (error) {
      warn("Could not load a design room's people", {
        event: "playground_people_failed",
        roomId,
        error: describe(error),
      });
    } finally {
      this.peopleLoading.delete(roomId);
    }
  }

  async loadOlder(roomId: string): Promise<void> {
    const room = this.rooms.get(roomId);
    if (room === undefined || room.loading || !room.hasMore) return;
    this.rooms.set(roomId, { ...room, loading: true });
    this.publish();
    await this.loadPage(roomId, room.messages[0]?.seq ?? null);
  }

  /** The person has seen the room through its newest message. */
  async markRead(roomId: string): Promise<void> {
    const chat = this.chats.get(roomId);
    const newest = this.rooms.get(roomId)?.messages.at(-1)?.seq;
    if (chat === undefined || newest === undefined || chat.unreadCount === 0) return;
    this.chats.set(roomId, { ...chat, unreadCount: 0 });
    this.publish();
    await designs.markChatRead(roomId, newest);
  }

  private async loadPage(roomId: string, beforeSeq: number | null): Promise<void> {
    try {
      const page = await designs.fetchChatMessages(roomId, { beforeSeq, limit: PAGE });
      const room = this.rooms.get(roomId);
      const held = room?.messages ?? [];
      const early = this.early.get(roomId) ?? [];
      this.early.delete(roomId);
      this.rooms.set(roomId, {
        messages: bySeq([...page.messages, ...held, ...early]),
        hasMore: page.hasMore,
        loading: false,
        error: null,
      });
    } catch (error) {
      const room = this.rooms.get(roomId);
      this.rooms.set(roomId, {
        messages: room?.messages ?? [],
        hasMore: room?.hasMore ?? false,
        loading: false,
        error: describe(error),
      });
    }
    this.publish();
  }

  private async loadActivity(roomId: string): Promise<void> {
    try {
      const snapshot = await designs.fetchRoomActivity(roomId);
      const items = new Map<string, ChatActivityItem>();
      for (const item of snapshot.items) items.set(activityKey(item), item);
      this.activity.set(roomId, items);
      this.publish();
    } catch (error) {
      warn("Could not load a design room's agent activity", {
        event: "playground_activity_failed",
        roomId,
        error: describe(error),
      });
    }
  }

  private onMessage(message: ChatMessage): void {
    const room = this.rooms.get(message.roomId);
    if (room === undefined) return;
    const userId = message.sender.userId;
    if (userId !== null && this.people.get(message.roomId)?.has(userId) === false)
      void this.loadPeople(message.roomId);
    if (room.loading) {
      this.early.set(message.roomId, [...(this.early.get(message.roomId) ?? []), message]);
    } else {
      this.rooms.set(message.roomId, { ...room, messages: bySeq([...room.messages, message]) });
    }
    this.publish();
  }

  private onActivity(item: ChatActivityItem): void {
    if (item.roomId === null) return;
    const items = this.activity.get(item.roomId) ?? new Map<string, ChatActivityItem>();
    const key = activityKey(item);
    const held = items.get(key);
    if (held !== undefined && held.revision >= item.revision) return;
    items.set(key, item);
    this.activity.set(item.roomId, items);
    this.publish();
  }

  private build(): Snapshot {
    return {
      version: (this.snapshot?.version ?? 0) + 1,
      chats: this.listed
        ? [...this.chats.values()].sort((a, b) =>
            (b.lastMessage?.sentAt ?? "").localeCompare(a.lastMessage?.sentAt ?? ""),
          )
        : null,
      listError: this.listError,
      stream: this.chatStream.state,
      rooms: new Map(this.rooms),
      activity: new Map(this.activity),
      people: new Map(this.people),
    };
  }

  private publish(): void {
    this.snapshot = this.build();
    for (const listener of this.listeners) listener();
  }
}
