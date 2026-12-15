import { sleep } from '../clients/mattermost-client.ts';
import type { Harness } from '../provider/harness.ts';
import {
  MattermostPlatform,
  type ChatPlatform,
  type PlatformActor,
  type PlatformPost,
} from './platform.ts';
import type { Turn } from './roles.ts';

/**
 * The human's side of the channel: post messages through {@link ChatPlatform},
 * collect what one or more agents say back, support mid-turn interruption once
 * a turn's status card enters `running`, and observe quiet silence windows.
 *
 * Switch posts a status card for each turn, on the agent's bot account, and
 * edits it in place from `Working…` to how the turn ended; the agent's own
 * words arrive as separate posts beside it. A reply is finished when the card
 * says the turn ended, or, with no card, when the agent has been quiet for
 * `QUIET_MS`. Posts are read again on every poll, so what is kept is each
 * post's final text, not the first draft of it.
 */

const QUIET_MS = 10_000;
const POLL_MS = 2_000;

export class NoReplyError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'NoReplyError';
  }
}

export interface AgentReply {
  /** Logical agent id from the scenario (e.g. 'agent' or 'reviewer'). */
  agentId: string;
  text: string;
  createdAtMs: number;
}

/** Post a message to a channel through `platform`, optionally `@mention`ing an agent. */
export async function postMessage(params: {
  platform: ChatPlatform;
  channelId: string;
  actor: PlatformActor;
  text: string;
  mention?: string | null;
  threadId?: string | null;
}): Promise<string> {
  const body = params.mention ? `@${params.mention} ${params.text}` : params.text;
  return params.platform.post({
    channelId: params.channelId,
    actor: params.actor,
    text: body,
    threadId: params.threadId,
  });
}

/**
 * Wait for one or more agents to finish replying in `channelId` after `sinceMs`.
 *
 * - `agentsByBotId` maps each agent's platform bot user id to its logical scenario id.
 * - If `onRunning` is provided, it is invoked once as soon as any agent's status
 *   card reaches `running` (used for mid-turn interruption scenarios).
 * - If `requireReply` is true (default), throws {@link NoReplyError} when every
 *   turn ends with no spoken text or the deadline passes with no reply.
 * - In multi-agent rooms (`agentsByBotId.size > 1`), after all visible turns end,
 *   waits an extra `settleQuietMs` (default `QUIET_MS`) so chained agent-to-agent
 *   handoffs settle before returning.
 */
export async function waitForAgentReplies(params: {
  platform: ChatPlatform;
  channelId: string;
  agentsByBotId: ReadonlyMap<string, string>;
  sinceMs: number;
  replyDeadlineMs: number;
  promptText: string;
  onRunning?: () => Promise<void>;
  requireReply?: boolean;
  settleQuietMs?: number;
  pollMs?: number;
}): Promise<AgentReply[]> {
  const {
    platform,
    channelId,
    agentsByBotId,
    sinceMs,
    replyDeadlineMs,
    promptText,
    onRunning,
    requireReply = true,
    settleQuietMs = QUIET_MS,
    pollMs = POLL_MS,
  } = params;

  const botIds = [...agentsByBotId.keys()];
  const multiAgent = botIds.length > 1;
  const deadline = Date.now() + replyDeadlineMs;
  const latest = new Map<string, PlatformPost>();
  let lastChangeMs = Date.now();
  let interruptFired = false;

  for (;;) {
    for (const post of await platform.postsFrom({ channelId, authorIds: botIds, sinceMs })) {
      if (post.isNoSessionNotice) {
        throw new NoReplyError(`Switch says no session is attending the room: «${post.text}»`);
      }
      const before = latest.get(post.id);
      if (
        before === undefined ||
        before.text !== post.text ||
        before.turnState !== post.turnState
      ) {
        latest.set(post.id, post);
        lastChangeMs = Date.now();
      }
    }

    const posts = [...latest.values()].sort((a, b) => a.createdAtMs - b.createdAtMs);
    const said = posts.filter((post) => !post.isStatusCard);
    const states = posts.map((post) => post.turnState).filter((state) => state !== null);

    if (!interruptFired && onRunning !== undefined && states.includes('running')) {
      interruptFired = true;
      await onRunning();
      lastChangeMs = Date.now();
    }

    const ended =
      states.length > 0 && states.every((state) => state !== 'queued' && state !== 'running');

    if (states.includes('error')) {
      throw new NoReplyError(
        `The agent's turn ended with an error. It said: ${said.map((post) => `«${post.text}»`).join(' ') || 'nothing'}`
      );
    }

    const quietLongEnough = Date.now() - lastChangeMs >= settleQuietMs;

    if (ended && said.length === 0 && !multiAgent) {
      if (requireReply) {
        throw new NoReplyError(
          `The agent's turn ended without a word in the room in answer to «${promptText}».`
        );
      }
      return [];
    }

    const settled = multiAgent
      ? said.length > 0 && (ended || states.length === 0) && quietLongEnough
      : said.length > 0 && (ended || (states.length === 0 && quietLongEnough));

    if (settled) {
      return groupRepliesByAgent(said, agentsByBotId);
    }

    if (Date.now() >= deadline) {
      if (!requireReply && said.length === 0) return [];
      throw new NoReplyError(
        said.length === 0
          ? `The agent did not reply within ${Math.round(replyDeadlineMs / 1000)} s to «${promptText}».`
          : `The agent's turn had not ended after ${Math.round(replyDeadlineMs / 1000)} s.`
      );
    }
    await sleep(pollMs);
  }
}

/**
 * Group contiguous posts by the same agent into one {@link AgentReply} while
 * preserving turn alternation between different agents in multi-agent exchanges.
 */
export function groupRepliesByAgent(
  posts: readonly PlatformPost[],
  agentsByBotId: ReadonlyMap<string, string>
): AgentReply[] {
  const replies: AgentReply[] = [];
  for (const post of posts) {
    const agentId = agentsByBotId.get(post.authorId) ?? post.authorId;
    const prev = replies[replies.length - 1];
    if (prev !== undefined && prev.agentId === agentId) {
      prev.text = `${prev.text}\n\n${post.text}`;
    } else {
      replies.push({ agentId, text: post.text, createdAtMs: post.createdAtMs });
    }
  }
  return replies;
}

/**
 * Observe a channel for `windowMs` and return any spoken (non-status-card)
 * posts from any agent in `agentBotIds`. Used for `silence_after` invariants.
 */
export async function observeSilence(params: {
  platform: ChatPlatform;
  channelId: string;
  agentBotIds: readonly string[];
  sinceMs: number;
  windowMs: number;
  pollMs?: number;
}): Promise<PlatformPost[]> {
  const { platform, channelId, agentBotIds, sinceMs, windowMs, pollMs = POLL_MS } = params;
  const deadline = Date.now() + windowMs;
  const seen = new Map<string, PlatformPost>();

  for (;;) {
    for (const post of await platform.postsFrom({ channelId, authorIds: agentBotIds, sinceMs })) {
      if (!post.isStatusCard) {
        seen.set(post.id, post);
      }
    }
    if (seen.size > 0 || Date.now() >= deadline) {
      return [...seen.values()].sort((a, b) => a.createdAtMs - b.createdAtMs);
    }
    await sleep(Math.min(pollMs, Math.max(50, deadline - Date.now())));
  }
}

/** Post a message nobody is addressed in (single-actor Mattermost helper). */
export async function postUnaddressed(harness: Harness, text: string): Promise<void> {
  const platform = new MattermostPlatform(harness.mattermost, harness.human.id);
  await postMessage({
    platform,
    channelId: harness.channel.id,
    actor: { id: 'human', username: harness.human.username, userId: harness.human.id },
    text,
  });
}

/** Post `@agent text` and return the agent's whole reply (single-actor Mattermost helper). */
export async function exchange(
  harness: Harness,
  text: string,
  replyDeadlineMs: number
): Promise<Turn> {
  const platform = new MattermostPlatform(harness.mattermost, harness.human.id);
  const sinceMs = Date.now() - 1;
  await postMessage({
    platform,
    channelId: harness.channel.id,
    actor: { id: 'human', username: harness.human.username, userId: harness.human.id },
    text,
    mention: harness.agent.name,
  });
  const replies = await waitForAgentReplies({
    platform,
    channelId: harness.channel.id,
    agentsByBotId: new Map([[harness.bot.id, 'agent']]),
    sinceMs,
    replyDeadlineMs,
    promptText: text,
  });
  return { from: 'agent', text: replies.map((r) => r.text).join('\n\n') };
}
