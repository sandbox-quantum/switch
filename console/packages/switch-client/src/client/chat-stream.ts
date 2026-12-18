import {
  type ChatMessage,
  chatMessageSchema,
  type ChatRemovalReason,
  chatRemovedSchema,
  type ChatStreamState,
  type ChatSummary,
  chatSummarySchema,
} from '../contracts/chats';
import { itemFrameSchema, itemRemovedFrameSchema, type RoomItem } from '../contracts/items';

/**
 * One live feed of a person's chats on one server and tenant.
 *
 * Connecting reads the chat list first and takes each room's newest sequence
 * as its cursor, then opens `GET /chats/events?after=room:seq,…`. The server
 * catches every room up from its cursor and says `ready`; only then is the
 * feed `live`. A dropped feed reconnects with backoff from the cursors it
 * reached, so nothing between is lost and nothing already delivered is
 * delivered again. A refused feed waits at least the `Retry-After` the server
 * sent. Pings carry no meaning beyond "the connection is alive":
 * a feed silent for longer than {@link STALL_MS} is treated as dropped.
 */

export const STALL_MS = 60_000;

export type ChatStreamSink = {
  message: (message: ChatMessage) => void;
  summary: (chat: ChatSummary) => void;
  removed: (roomId: string, reason: ChatRemovalReason) => void;
  state: (state: ChatStreamState, detail: string | null) => void;
  /** An item on a room made or changed; for apps that show items, none otherwise. */
  item?: (item: RoomItem) => void;
  itemRemoved?: (roomId: string, itemId: string) => void;
};

export type ChatStreamDeps = {
  listChats: () => Promise<ChatSummary[]>;
  /** Open the event stream; the response body is read until it ends. */
  open: (after: string, signal: AbortSignal) => Promise<Response>;
  /** Whether a failure means the person is signed out, so retrying cannot help. */
  isUnauthorized: (error: unknown) => boolean;
  sink: ChatStreamSink;
  /** Delay before reconnect attempt `attempt` (0-based). */
  backoffMs: (attempt: number) => number;
  setTimer: (fn: () => void, ms: number) => () => void;
  warn: (message: string, context: Record<string, unknown>) => void;
};

/**
 * A doubling step with jitter: somewhere between half of it and all of it, so
 * the feeds a lost server dropped at the same moment don't all come back at
 * the same moment, and keep apart as the steps double.
 */
export function defaultBackoffMs(attempt: number): number {
  const step = Math.min(30_000, 1000 * 2 ** attempt);
  return Math.round(step / 2 + Math.random() * (step / 2));
}

/** A feed the server refused, with how long it asked to be left alone, if it said. */
export class FeedRefused extends Error {
  constructor(
    message: string,
    readonly retryAfterMs: number | null
  ) {
    super(message);
  }
}

/** The response's `Retry-After`, seconds or an HTTP date, in milliseconds from `now`; null without one. */
export function retryAfterMs(response: Response, now: number): number | null {
  const value = response.headers.get('Retry-After')?.trim();
  if (!value) return null;
  if (/^\d+$/.test(value)) return Number(value) * 1000;
  const at = Date.parse(value);
  return Number.isNaN(at) ? null : Math.max(0, at - now);
}

/** How long to wait before retry `attempt`: the backoff, or longer if the server asked. */
export function retryWaitMs(
  backoffMs: (attempt: number) => number,
  attempt: number,
  error: unknown
): number {
  const backoff = backoffMs(attempt);
  const asked = error instanceof FeedRefused ? error.retryAfterMs : null;
  return asked === null ? backoff : Math.max(backoff, asked);
}

type Frame = { event: string; data: string };

/** A response body's chunks, read the same way in Node and in every browser. */
export async function* bodyChunks(body: ReadableStream<Uint8Array>): AsyncGenerator<Uint8Array> {
  const reader = body.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      yield value;
    }
  } finally {
    reader.releaseLock();
  }
}

/** Server-sent event frames from a byte stream; `onChunk` fires for every chunk, pings included. */
export async function* sseFrames(
  body: AsyncIterable<Uint8Array>,
  onChunk: () => void
): AsyncGenerator<Frame> {
  const decoder = new TextDecoder();
  let buffered = '';
  for await (const chunk of body) {
    onChunk();
    buffered += decoder.decode(chunk, { stream: true }).replace(/\r\n/g, '\n');
    let at = buffered.indexOf('\n\n');
    while (at !== -1) {
      const block = buffered.slice(0, at);
      buffered = buffered.slice(at + 2);
      let event = 'message';
      const data: string[] = [];
      for (const line of block.split('\n')) {
        if (line.startsWith(':')) continue;
        if (line.startsWith('event:')) event = line.slice(6).trim();
        else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
      }
      if (data.length) yield { event, data: data.join('\n') };
      at = buffered.indexOf('\n\n');
    }
  }
}

class StreamClosed extends Error {}

function roomIdOf(data: string): unknown {
  try {
    return (JSON.parse(data) as { roomId?: unknown } | null)?.roomId ?? null;
  } catch {
    return null;
  }
}

export class ChatStream {
  private readonly cursors = new Map<string, number>();
  private stopped = false;
  private running = false;
  private abort: AbortController | null = null;
  /** Ends the backoff wait early; set only while the loop is waiting to retry. */
  private wake: (() => void) | null = null;
  private attempt = 0;
  /**
   * Stopped while a connection was open or waiting: if `start` comes before
   * the loop notices, the abort that stop caused is not a drop.
   */
  private restarted = false;
  private current: { state: ChatStreamState; detail: string | null } = {
    state: 'connecting',
    detail: null,
  };

  constructor(private readonly deps: ChatStreamDeps) {}

  get state(): { state: ChatStreamState; detail: string | null } {
    return this.current;
  }

  /** The sequence each room has been delivered through. */
  cursor(roomId: string): number | undefined {
    return this.cursors.get(roomId);
  }

  /** Start, or reconnect now if the feed is waiting to retry or gave up. */
  start(): void {
    this.stopped = false;
    if (this.running && !this.wake) return;
    this.attempt = 0;
    if (this.wake) this.wake();
    else void this.loop();
  }

  /** Drop the connection and reconnect from the cursors reached. */
  resync(): void {
    if (this.stopped) return;
    this.abort?.abort();
    this.start();
  }

  stop(): void {
    this.stopped = true;
    this.restarted = this.running;
    this.wake?.();
    this.abort?.abort();
    this.abort = null;
  }

  private setState(state: ChatStreamState, detail: string | null): void {
    if (this.current.state === state && this.current.detail === detail) return;
    this.current = { state, detail };
    this.deps.sink.state(state, detail);
  }

  private async loop(): Promise<void> {
    this.running = true;
    try {
      while (!this.stopped) {
        try {
          await this.connectOnce();
          throw new Error('The server closed the live feed.');
        } catch (error) {
          if (this.stopped) return;
          if (this.restarted) {
            this.restarted = false;
            continue;
          }
          const detail = error instanceof Error ? error.message : String(error);
          if (this.deps.isUnauthorized(error)) {
            this.setState('offline', detail);
            return;
          }
          this.setState('offline', detail);
          const wait = retryWaitMs(this.deps.backoffMs, this.attempt++, error);
          await new Promise<void>((resolve) => {
            let cancel = (): void => {};
            this.wake = () => {
              this.wake = null;
              cancel();
              resolve();
            };
            cancel = this.deps.setTimer(() => this.wake?.(), wait);
          });
        }
      }
    } finally {
      this.running = false;
    }
  }

  private afterParam(): string {
    return [...this.cursors].map(([roomId, seq]) => `${roomId}:${seq}`).join(',');
  }

  private async connectOnce(): Promise<void> {
    this.restarted = false;
    this.setState('connecting', null);
    const chats = await this.deps.listChats();
    if (this.stopped) return;
    for (const chat of chats) {
      if (!this.cursors.has(chat.roomId)) this.cursors.set(chat.roomId, chat.lastMessage?.seq ?? 0);
      this.deps.sink.summary(chat);
    }
    const abort = new AbortController();
    this.abort = abort;
    const stall = { cancel: (): void => {} };
    const armStall = () => {
      stall.cancel();
      stall.cancel = this.deps.setTimer(() => abort.abort(), STALL_MS);
    };
    try {
      armStall();
      const response = await this.deps.open(this.afterParam(), abort.signal);
      if (!response.ok)
        throw new FeedRefused(
          `The live feed was refused (${response.status}).`,
          retryAfterMs(response, Date.now())
        );
      if (!response.body) throw new Error('The live feed has no body.');
      this.setState('catching-up', null);
      for await (const frame of sseFrames(bodyChunks(response.body), armStall)) {
        if (this.stopped) return;
        try {
          this.handle(frame);
        } catch (error) {
          this.deps.warn('Skipped a live chat event that does not match the contract', {
            event: 'chat_event_invalid',
            frameEvent: frame.event,
            roomId: roomIdOf(frame.data),
            error: error instanceof Error ? error.message : String(error),
          });
        }
      }
    } catch (error) {
      if (abort.signal.aborted && !this.stopped)
        throw new StreamClosed('The live feed stalled or was restarted.');
      throw error;
    } finally {
      stall.cancel();
      if (this.abort === abort) this.abort = null;
    }
  }

  /** Moves the room's cursor to `seq`; false for an event already delivered. */
  private advance(roomId: string, seq: number): boolean {
    const cursor = this.cursors.get(roomId);
    if (cursor !== undefined && seq <= cursor) return false;
    this.cursors.set(roomId, seq);
    return true;
  }

  private handle(frame: Frame): void {
    const data: unknown = JSON.parse(frame.data);
    switch (frame.event) {
      case 'message': {
        const message = chatMessageSchema.parse(data);
        if (!this.advance(message.roomId, message.seq)) return;
        this.deps.sink.message(message);
        return;
      }
      case 'item': {
        const { roomId, seq, item } = itemFrameSchema.parse(data);
        if (!this.advance(roomId, seq)) return;
        this.deps.sink.item?.(item);
        return;
      }
      case 'item.removed': {
        const { roomId, seq, itemId } = itemRemovedFrameSchema.parse(data);
        if (!this.advance(roomId, seq)) return;
        this.deps.sink.itemRemoved?.(roomId, itemId);
        return;
      }
      case 'chat': {
        const chat = chatSummarySchema.parse(data);
        this.deps.sink.summary(chat);
        return;
      }
      case 'chat.removed': {
        const { roomId, reason } = chatRemovedSchema.parse(data);
        this.cursors.delete(roomId);
        this.deps.sink.removed(roomId, reason);
        return;
      }
      case 'ready':
        this.attempt = 0;
        this.setState('live', null);
        return;
      default:
        return;
    }
  }
}
