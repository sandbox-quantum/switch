import type {
  BackgroundTask,
  HostBody,
  Item,
  Origin,
  Session,
} from '@switch-console/shared/session-v1';
import type { ProviderRuntimeEvent } from '../events';
import { Redactions } from '../host/redaction';
import type { ToolDetailParts } from '../host/tool-detail-buffer';
import { toolDetailText } from './tool-detail-text';

/** The tool call a provider item names, as the host holds it; null for one it holds nothing of. */
export type ToolDetailSource = (turnId: string, providerItemId: string) => ToolDetailParts | null;

type TurnContext = { commandId: string | null; origin: Origin | null };

/** As much text as one published item carries; longer text goes in `:part:` items after it. */
export const ITEM_PART_CHARACTERS = 4096;

/**
 * `item` with `text`, as the items it is published as: the first under the
 * item's own id, and each further {@link ITEM_PART_CHARACTERS} of text under
 * `<id>:part:<n>`. At least `minimum` of them, so an item whose text has grown
 * shorter still updates every part it was published in before.
 */
export function itemParts(item: Item, text: string, minimum: number): Item[] {
  const characters = Array.from(text);
  const count = Math.max(1, Math.ceil(characters.length / ITEM_PART_CHARACTERS), minimum);
  return Array.from({ length: count }, (_, index) => ({
    ...structuredClone(item),
    itemId: index === 0 ? item.itemId : `${item.itemId}:part:${index}`,
    text: characters
      .slice(index * ITEM_PART_CHARACTERS, (index + 1) * ITEM_PART_CHARACTERS)
      .join(''),
  }));
}
type BufferedItem = { item: Item; emittedAt: number; dirty: boolean; parts: number };
type TurnStatus = Extract<HostBody, { type: 'turn.upsert' }>['status'];
/**
 * What the turn's own row carries beyond its status. Every publication of the
 * turn carries all of it, since each replaces the last whole.
 */
type TurnState = {
  status: TurnStatus;
  outputTokens?: number;
  background?: BackgroundTask[];
  /** When the token count was last published, and whether it has moved since. */
  tokensAt: number;
  tokensDirty: boolean;
  /** Whether the last publication showed background work, so its end is published too. */
  showedBackground: boolean;
};

/**
 * How often a running turn's token count is published. Every revision is a
 * write wherever the turn is shown, and a reader watching a count go up does
 * not need it more often than this.
 */
export const TOKEN_COUNT_INTERVAL_MS = 2000;
/** How much of the background work a turn carries. */
export const MAX_BACKGROUND_TASKS = 20;
const MAX_BACKGROUND_TEXT = 200;

function newTurnState(): TurnState {
  return { status: 'running', tokensAt: -Infinity, tokensDirty: false, showedBackground: false };
}

/** Projects chat and tool summaries only. The host owns sequencing and durable publication. */
const SWITCH_POST_TOOL =
  /^(?:Run\s+)?(?:mcp__switch__|mcp_switch_|mcp__editor_switch_[^_\s]+__|switch[._])(post_message|send_targeted_message|send_attachment)(?:[\s:]|$)/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function targetRoomIdFromItem(
  item: { title: string; tool?: string; toolName?: string; payload?: Record<string, unknown> },
  previous?: string
): string | undefined {
  const isSwitchPost =
    SWITCH_POST_TOOL.test(item.tool ?? '') ||
    SWITCH_POST_TOOL.test(item.toolName ?? '') ||
    SWITCH_POST_TOOL.test(item.title);
  if (!isSwitchPost) return undefined;
  const payload = item.payload;
  if (isRecord(payload)) {
    const candidates = [
      payload.room_id,
      isRecord(payload.input) ? payload.input.room_id : undefined,
      isRecord(payload.arguments) ? payload.arguments.room_id : undefined,
    ];
    for (const candidate of candidates) {
      if (typeof candidate === 'string' && candidate.trim()) {
        return candidate.trim();
      }
    }
  }
  return previous;
}

export class ChatProjector {
  private readonly turns = new Map<string, TurnContext>();
  private readonly items = new Map<string, BufferedItem>();
  private readonly hidden = new Set<string>();
  private readonly childEvents = new Map<string, number>();
  private readonly turnStates = new Map<string, TurnState>();
  /** The turn the agent's background work is shown on: the latest to start. */
  private backgroundTurn: string | null = null;
  private background: BackgroundTask[] = [];

  /**
   * `redactions`, the service tokens the session was handed, are scrubbed
   * from an assistant message's whole text before it is split into parts,
   * and text still streaming in holds back what could be the start of one,
   * so no published revision or part carries a token in pieces.
   *
   * `toolDetail` is null unless this session's agent has opted in to showing
   * what a tool did: then a tool call's text is its redacted, bounded input
   * and output, and otherwise it stays empty and nothing of a tool call
   * leaves the host.
   */
  constructor(
    private readonly session: Session,
    private readonly redactions: Redactions | null,
    private readonly toolDetail: ToolDetailSource | null = null
  ) {}

  restore(items: Item[]): void {
    for (const item of items) {
      if (item.kind !== 'tool-activity' || !item.subagent) continue;
      this.items.set(item.itemId, {
        item: structuredClone(item),
        emittedAt: -Infinity,
        dirty: false,
        parts: 1,
      });
    }
  }

  bindTurn(turnId: string, context: TurnContext): void {
    if (this.turns.has(turnId)) throw new Error('Turn is already bound.');
    this.turns.set(turnId, structuredClone(context));
  }

  ingest(event: ProviderRuntimeEvent, now: number): HostBody[] {
    if (event.sessionId !== this.session.sessionId || event.provider !== this.session.provider)
      throw new Error('Provider event identity mismatch.');
    switch (event.type) {
      case 'session.state.changed':
        this.session.status = event.status;
        return [{ type: 'session.upsert', session: structuredClone(this.session) }];
      case 'session.exited':
        if (this.session.status !== 'error') this.session.status = 'stopped';
        return [
          ...this.flush(now, true),
          { type: 'session.upsert', session: structuredClone(this.session) },
        ];
      case 'turn.started': {
        const bodies: HostBody[] = [];
        const previous = this.backgroundTurn;
        const state = this.turnState(event.turnId);
        state.status = 'running';
        this.backgroundTurn = event.turnId;
        // Background work moves to the newest turn: the one before stops
        // showing it, so its status can come down.
        const before = previous === null ? undefined : this.turnStates.get(previous);
        if (previous !== event.turnId && before?.showedBackground)
          bodies.push(this.turnBody(previous!, before));
        bodies.push(this.turnBody(event.turnId, state));
        return bodies;
      }
      case 'turn.progress': {
        const state = this.turnState(event.turnId);
        if (state.outputTokens === event.outputTokens) return [];
        state.outputTokens = event.outputTokens;
        state.tokensDirty = true;
        return this.emitTokens(event.turnId, state, now);
      }
      case 'session.background': {
        const tasks = event.tasks.slice(0, MAX_BACKGROUND_TASKS).map((task) => ({
          taskId: task.taskId,
          description: this.visible(task.description, true).slice(0, MAX_BACKGROUND_TEXT),
          kind: task.kind,
        }));
        if (JSON.stringify(tasks) === JSON.stringify(this.background)) return [];
        this.background = tasks;
        const turnId = this.backgroundTurn;
        const state = turnId === null ? undefined : this.turnStates.get(turnId);
        return turnId !== null && state ? [this.turnBody(turnId, state)] : [];
      }
      case 'turn.completed': {
        const state = this.turnState(event.turnId);
        state.status = event.outcome;
        state.tokensDirty = false;
        // Only the turn that shows the background work is kept, for its updates.
        for (const turnId of this.turnStates.keys())
          if (turnId !== event.turnId && turnId !== this.backgroundTurn)
            this.turnStates.delete(turnId);
        return [...this.flush(now, true), this.turnBody(event.turnId, state)];
      }
      case 'item.started':
      case 'item.updated':
      case 'item.completed': {
        const child = event.item.type === 'subagent';
        const key =
          child && event.item.nativeChildId
            ? JSON.stringify([event.turnId, 'subagent', event.item.nativeChildId])
            : JSON.stringify([event.turnId, event.item.id]);
        if (event.item.type === 'reasoning') {
          this.hidden.add(key);
          return [];
        }
        const context = this.context(event.turnId);
        const previous = this.items.get(key);
        if (child) {
          const at = Date.parse(event.createdAt);
          const prior = this.childEvents.get(key);
          if (prior !== undefined && at < prior) return [];
          // A repeated start cannot reopen a child that already finished.
          if (
            previous &&
            previous.item.status !== 'in-progress' &&
            event.item.status === 'in_progress'
          )
            return [];
          this.childEvents.set(key, at);
        }
        const kind =
          event.item.type === 'assistant_message'
            ? 'assistant-message'
            : event.item.type === 'user_message'
              ? 'user-message'
              : 'tool-activity';
        // Vendor payloads are not a shared tool summary; only the host's redacted rendering is.
        const toolText =
          kind === 'tool-activity' && !child
            ? this.toolText(event.turnId, event.item.id, event.item.status)
            : '';
        const item: Item = {
          itemId: key,
          turnId: event.turnId,
          revision: previous?.item.revision ?? 0,
          kind,
          ...(child ? { subagent: true } : {}),
          status: event.item.status === 'in_progress' ? 'in-progress' : event.item.status,
          title: this.visible(
            child && event.item.toolName && event.item.toolName !== event.item.title
              ? `${event.item.toolName}: ${event.item.title}`
              : child && !event.item.title
                ? (previous?.item.title ?? 'Subagent')
                : event.item.title,
            true
          ).slice(0, ITEM_PART_CHARACTERS),
          text:
            kind === 'tool-activity' ? toolText : (event.item.text ?? previous?.item.text ?? ''),
          attachments: [],
          origin: kind === 'user-message' ? context.origin : null,
          ...(kind === 'tool-activity' && event.item.description
            ? {
                description: this.visible(event.item.description, true).slice(
                  0,
                  ITEM_PART_CHARACTERS
                ),
              }
            : {}),
          ...(kind === 'tool-activity' && event.item.tool
            ? { tool: this.visible(event.item.tool, true).slice(0, ITEM_PART_CHARACTERS) }
            : {}),
          ...(kind === 'tool-activity'
            ? (() => {
                const targetRoomId = targetRoomIdFromItem(event.item, previous?.item.targetRoomId);
                return targetRoomId
                  ? { targetRoomId: targetRoomId.slice(0, ITEM_PART_CHARACTERS) }
                  : {};
              })()
            : {}),
        };
        if (
          child &&
          previous &&
          previous.item.status === item.status &&
          previous.item.title === item.title
        )
          return [];
        const buffered = {
          item,
          emittedAt: previous?.emittedAt ?? -Infinity,
          dirty: true,
          parts: previous?.parts ?? 1,
        };
        this.items.set(key, buffered);
        return this.emitItem(buffered, now, event.type === 'item.completed');
      }
      case 'content.delta': {
        const key = JSON.stringify([event.turnId, event.itemId]);
        if (this.hidden.has(key)) return [];
        const buffered = this.items.get(key);
        if (!buffered || buffered.item.kind !== 'assistant-message')
          throw new Error('Text delta has no assistant item.');
        buffered.item.text += event.delta;
        buffered.dirty = true;
        return this.emitItem(buffered, now, false);
      }
      case 'item.delta': {
        // Reasoning stays on the execution host, and tool output with it unless opted in.
        const buffered = this.items.get(JSON.stringify([event.turnId, event.itemId]));
        if (!buffered || buffered.item.kind !== 'tool-activity' || !this.toolDetail) return [];
        buffered.item.text = this.toolText(event.turnId, event.itemId, buffered.item.status);
        buffered.dirty = true;
        return this.emitItem(buffered, now, false);
      }
      default:
        return [];
    }
  }

  /** Call on a 250ms host tick, and before publishing terminal state. */
  flush(now: number, final: boolean): HostBody[] {
    return [
      ...[...this.items.values()].flatMap((item) => this.emitItem(item, now, final)),
      ...[...this.turnStates].flatMap(([turnId, state]) => this.emitTokens(turnId, state, now)),
    ];
  }

  private emitTokens(turnId: string, state: TurnState, now: number): HostBody[] {
    if (!state.tokensDirty || now - state.tokensAt < TOKEN_COUNT_INTERVAL_MS) return [];
    return [this.turnBody(turnId, state, now)];
  }

  private turnState(turnId: string): TurnState {
    let state = this.turnStates.get(turnId);
    if (!state) {
      state = newTurnState();
      this.turnStates.set(turnId, state);
    }
    return state;
  }

  /** The turn's row as it stands, whole. */
  private turnBody(turnId: string, state: TurnState, now?: number): HostBody {
    if (now !== undefined) state.tokensAt = now;
    state.tokensDirty = false;
    const background = turnId === this.backgroundTurn ? this.background : [];
    const showBackground = background.length > 0 || state.showedBackground;
    state.showedBackground = background.length > 0;
    return {
      type: 'turn.upsert',
      turnId,
      status: state.status,
      commandId: this.context(turnId).commandId,
      ...(state.outputTokens !== undefined ? { outputTokens: state.outputTokens } : {}),
      ...(showBackground ? { background: structuredClone(background) } : {}),
    };
  }

  private emitItem(buffer: BufferedItem, now: number, final: boolean): HostBody[] {
    if (!buffer.dirty || (!final && now - buffer.emittedAt < 250)) return [];
    buffer.item.revision += 1;
    buffer.emittedAt = now;
    buffer.dirty = false;
    const parts = itemParts(buffer.item, this.visible(buffer.item.text, final), buffer.parts);
    buffer.parts = parts.length;
    return parts.map((item) => ({ type: 'item.upsert' as const, item }));
  }

  private toolText(turnId: string, providerItemId: string, status: string): string {
    const detail = this.toolDetail?.(turnId, providerItemId);
    if (!detail) return '';
    const streaming = status === 'in_progress' || status === 'in-progress';
    return toolDetailText(detail, this.redactions ?? new Redactions(), streaming);
  }

  private visible(text: string, final: boolean): string {
    if (!this.redactions) return text;
    const held = final ? 0 : this.redactions.unfinished(text);
    return this.redactions.text(text.slice(0, text.length - held));
  }

  private context(turnId: string): TurnContext {
    const context = this.turns.get(turnId);
    if (!context) throw new Error('Bind verified command origin before processing the turn.');
    return context;
  }
}
