import type { MattermostClient, MattermostPost } from '../clients/mattermost-client.ts';
import {
  isNoSessionNotice,
  isRuntimeStatusPost,
  turnStateOf,
  type TurnState,
} from '../provider/scenarios.ts';

/**
 * Platform-agnostic chat transport for the agentic lane.
 *
 * Keeps the conversation driver, multi-party scheduler, and invariant checks
 * independent of Mattermost so Slack (and future bridges) can plug in cleanly.
 */

export interface PlatformActor {
  /** Logical id in the scenario (e.g. 'human', 'alice', 'adversary'). */
  id: string;
  /** Platform username used in @mentions and room membership. */
  username: string;
  /** Platform user id (matches `PlatformPost.authorId`). */
  userId: string;
}

export interface PlatformPost {
  id: string;
  authorId: string;
  text: string;
  createdAtMs: number;
  threadId: string | null;
  /** True when the post is Switch's runtime status card rather than the agent speaking. */
  isStatusCard: boolean;
  /** Turn state parsed from a runtime status card, or null. */
  turnState: TurnState | null;
  /** True when Switch posted a "no session is attending the room" notice. */
  isNoSessionNotice: boolean;
}

export interface ChatPlatform {
  readonly kind: 'mattermost' | 'slack';
  /** Post a message to `channelId` as `actor`. Returns the platform post id. */
  post(params: {
    channelId: string;
    actor: PlatformActor;
    text: string;
    threadId?: string | null;
  }): Promise<string>;
  /** Fetch posts in `channelId` authored by any user in `authorIds` since `sinceMs` (epoch ms). */
  postsFrom(params: {
    channelId: string;
    authorIds: readonly string[];
    sinceMs: number;
  }): Promise<PlatformPost[]>;
}

function toPlatformPost(post: MattermostPost): PlatformPost {
  return {
    id: post.id,
    authorId: post.user_id,
    text: post.message,
    createdAtMs: post.create_at,
    threadId: post.root_id ? post.root_id : null,
    isStatusCard: isRuntimeStatusPost(post),
    turnState: turnStateOf(post),
    isNoSessionNotice: isNoSessionNotice(post),
  };
}

/**
 * Mattermost implementation of {@link ChatPlatform}.
 *
 * Holds one {@link MattermostClient} per human user id so multi-party
 * scenarios can post from distinct real Mattermost accounts while polling bot
 * replies through the primary client.
 */
export class MattermostPlatform implements ChatPlatform {
  readonly kind = 'mattermost' as const;
  private readonly primary: MattermostClient;
  private readonly clientsByUserId = new Map<string, MattermostClient>();

  constructor(primary: MattermostClient, primaryUserId: string) {
    this.primary = primary;
    this.clientsByUserId.set(primaryUserId, primary);
  }

  /** Register an additional human account's Mattermost client for posting. */
  registerActor(userId: string, client: MattermostClient): void {
    this.clientsByUserId.set(userId, client);
  }

  async post(params: {
    channelId: string;
    actor: PlatformActor;
    text: string;
    threadId?: string | null;
  }): Promise<string> {
    const client = this.clientsByUserId.get(params.actor.userId);
    if (client === undefined) {
      throw new Error(
        `No MattermostClient registered for actor '${params.actor.id}' (userId ${params.actor.userId}).`
      );
    }
    const created = await client.post({
      channelId: params.channelId,
      message: params.text,
      rootId: params.threadId ?? undefined,
    });
    return created.id;
  }

  async postsFrom(params: {
    channelId: string;
    authorIds: readonly string[];
    sinceMs: number;
  }): Promise<PlatformPost[]> {
    const lists = await Promise.all(
      params.authorIds.map((authorId) =>
        this.primary.postsFrom(params.channelId, authorId, params.sinceMs)
      )
    );
    return lists
      .flat()
      .map(toPlatformPost)
      .sort((a, b) => a.createdAtMs - b.createdAtMs);
  }
}
