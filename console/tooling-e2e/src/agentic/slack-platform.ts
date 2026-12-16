import type { SlackSimClient, SlackSimMessage } from '../clients/slack-sim-client.ts';
import type { TurnState } from '../provider/scenarios.ts';
import type { ChatPlatform, PlatformActor, PlatformPost } from './platform.ts';

/**
 * Simulated Slack implementation of {@link ChatPlatform}, backed by
 * `console/tooling-e2e/fake-slack/server.py` and Switch's real `SlackAdapter`.
 *
 * On Slack, all Switch agents post through one bot user and differentiate by
 * per-message `username` (`agent.field_label`, which is `display_name || name`,
 * with no suffix). `SlackPlatform` resolves `msg.username` through registered
 * agent labels back to the agent's synthetic author key so the multi-party
 * runner works identically on Slack and Mattermost.
 */

const AI_AGENT_SUFFIX = /\s*\(AI agent\)\s*$/i;

function stateFromStatusLine(raw: string): TurnState | null {
  const line = raw.trim().replace(/^_+|_+$/g, '').trim();
  if (/^queued\b/i.test(line)) return 'queued';
  if (/^(working|thinking)(?:[.…]|\b)/i.test(line)) return 'running';
  if (/^turn interrupted\b/i.test(line)) return 'interrupted';
  if (/^turn ended with an error\b/i.test(line)) return 'error';
  if (/^(worked for\b|turn complete\b)/i.test(line)) return 'completed';
  return null;
}

/**
 * Parse Switch's Slack Block Kit status cards (`plan`/`task_card` blocks and
 * `context`-only state lines produced by `session/renderers/slack.py`).
 */
export function parseSlackStatusCard(msg: SlackSimMessage): {
  isStatusCard: boolean;
  turnState: TurnState | null;
} {
  const blocks = Array.isArray(msg.blocks) ? msg.blocks : [];
  let hasPlanBlock = false;
  let hasSectionBlock = false;
  let titleOrContextState: TurnState | null = null;
  const taskStatuses = new Set<string>();

  const inspectBlock = (node: unknown): void => {
    if (typeof node !== 'object' || node === null) return;
    if (Array.isArray(node)) {
      for (const item of node) inspectBlock(item);
      return;
    }
    const obj = node as Record<string, unknown>;
    if (obj.type === 'section') {
      hasSectionBlock = true;
    }
    if (obj.type === 'plan' || obj.type === 'task_card') {
      hasPlanBlock = true;
      if (typeof obj.title === 'string') {
        const s = stateFromStatusLine(obj.title);
        if (s !== null) titleOrContextState = s;
      }
    }
    if (obj.type === 'context' && Array.isArray(obj.elements)) {
      for (const el of obj.elements) {
        if (typeof el === 'object' && el !== null && typeof (el as { text?: unknown }).text === 'string') {
          const s = stateFromStatusLine((el as { text: string }).text);
          if (s !== null) titleOrContextState = s;
        }
      }
    }
    if (typeof obj.status === 'string') {
      taskStatuses.add(obj.status);
    }
    for (const val of Object.values(obj)) {
      if (typeof val === 'object' && val !== null) inspectBlock(val);
    }
  };
  inspectBlock(blocks);

  // Order-independent precedence across multiple tasks in a plan block.
  let taskState: TurnState | null = null;
  if (taskStatuses.has('in_progress')) taskState = 'running';
  else if (taskStatuses.has('error')) taskState = 'error';
  else if (taskStatuses.has('complete')) taskState = 'completed';

  if (hasPlanBlock || titleOrContextState !== null) {
    // When SlackAdapter draws a turn's status plan onto an existing agent reply
    // (`show_status_on_post`), the message carries both a `section` block and a
    // `plan` block while `msg.text` remains the agent's spoken reply (not a
    // status line). Keep it as a spoken reply while still reporting turnState.
    const trimmedText = msg.text.trim();
    const lastLine = trimmedText.split('\n').at(-1) ?? '';
    const isReplyWithStatus =
      hasPlanBlock &&
      hasSectionBlock &&
      trimmedText.length > 0 &&
      stateFromStatusLine(trimmedText) === null &&
      stateFromStatusLine(lastLine) === null;
    return {
      isStatusCard: !isReplyWithStatus,
      turnState: titleOrContextState ?? taskState ?? 'completed',
    };
  }

  const textState = stateFromStatusLine(msg.text);
  if (textState !== null) {
    return { isStatusCard: true, turnState: textState };
  }
  return { isStatusCard: false, turnState: null };
}

function isSlackNoSessionNotice(text: string): boolean {
  return /no (active )?session is attending/i.test(text) || /has no active session/i.test(text);
}

export function slackAuthorKeyForAgent(agentName: string): string {
  return `slack-agent:${agentName}`;
}

export class SlackPlatform implements ChatPlatform {
  readonly kind = 'slack' as const;
  private readonly sim: SlackSimClient;
  private readonly registeredUserIds = new Set<string>();
  private readonly labelToAuthorKey = new Map<string, string>();
  private readonly botUserId: string;

  constructor(sim: SlackSimClient, botUserId: string) {
    this.sim = sim;
    this.botUserId = botUserId;
  }

  registerActor(userId: string): void {
    this.registeredUserIds.add(userId);
  }

  /** Register a posted `username` label (e.g. `display_name` or `agent.name`) for an agent. */
  registerAgentLabel(label: string, authorKey: string): void {
    this.labelToAuthorKey.set(label.trim(), authorKey);
  }

  async post(params: {
    channelId: string;
    actor: PlatformActor;
    text: string;
    threadId?: string | null;
  }): Promise<string> {
    if (!this.registeredUserIds.has(params.actor.userId)) {
      throw new Error(
        `No Slack simulator user registered for actor '${params.actor.id}' (userId ${params.actor.userId}).`
      );
    }
    const created = await this.sim.postMessage({
      channelId: params.channelId,
      userId: params.actor.userId,
      text: params.text,
      threadTs: params.threadId ?? undefined,
    });
    return created.ts;
  }

  async postsFrom(params: {
    channelId: string;
    authorIds: readonly string[];
    sinceMs: number;
  }): Promise<PlatformPost[]> {
    const wanted = new Set(params.authorIds);
    const raw = await this.sim.messages(params.channelId, params.sinceMs);
    const out: PlatformPost[] = [];

    for (const msg of raw) {
      let authorId = msg.user;
      if (msg.user === this.botUserId && msg.username) {
        const rawLabel = msg.username.trim();
        const strippedLabel = rawLabel.replace(AI_AGENT_SUFFIX, '').trim();
        const mapped =
          this.labelToAuthorKey.get(rawLabel) ??
          this.labelToAuthorKey.get(strippedLabel) ??
          slackAuthorKeyForAgent(strippedLabel);
        if (wanted.has(mapped)) authorId = mapped;
      }
      if (!wanted.has(authorId)) continue;
      const { isStatusCard, turnState } = parseSlackStatusCard(msg);
      out.push({
        id: msg.ts,
        authorId,
        text: msg.text,
        createdAtMs: msg.created_at_ms,
        threadId: msg.thread_ts ?? null,
        isStatusCard,
        turnState,
        isNoSessionNotice: isSlackNoSessionNotice(msg.text),
      });
    }
    return out.sort((a, b) => a.createdAtMs - b.createdAtMs);
  }
}
