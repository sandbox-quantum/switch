import { z } from 'zod';
import { readsAsSwitchBuddy } from '../model/switch-buddy';
import { chatCardAnswerSchema, chatCardPressSchema, uiSpecSchema } from './ui-spec';

/**
 * A chat is a Switch room the signed-in person is a member of and that has at
 * least one agent in it. Everything here is the gateway's `/chats` contract,
 * parsed at the main-process boundary so the renderer only ever sees values
 * that matched it.
 */

export const chatAgentSchema = z.object({
  id: z.string(),
  name: z.string(),
  displayName: z.string().nullable(),
  iconUrl: z.string().nullable(),
  provider: z.string().nullable(),
  // The rest default for a server older than group chats, which does not send them.
  alias: z.string().nullable().default(null),
  ownerName: z.string().nullable().default(null),
  ownedByViewer: z.boolean().default(false),
});
export type ChatAgent = z.infer<typeof chatAgentSchema>;

export const chatSummarySchema = z.object({
  roomId: z.string(),
  name: z.string(),
  channelType: z.enum(['lobby', 'channel_public', 'channel_private', 'group', 'direct']),
  bridgeType: z.string().nullable(),
  channelName: z.string().nullable(),
  agents: z.array(chatAgentSchema),
  canManage: z.boolean(),
  /** The viewer may add agents and people: anyone in the chat may. Absent from a server
   * older than that, where only the manager could (`canAddToChat`). */
  canAddMembers: z.boolean().optional(),
  /** The viewer owns one of the agents, which keeps them in the room: they cannot leave it. */
  ownsAgent: z.boolean().default(false),
  /** The people in the chat, by user id, sorted; empty from a server older than group chats. */
  memberUserIds: z.array(z.string()).default([]),
  /** 0 from a server older than group chats. */
  memberCount: z.number().int().default(0),
  /** Messages since the viewer last read the chat; 0 from a server older than read positions. */
  unreadCount: z.number().int().default(0),
  lastMessage: z
    .object({
      seq: z.number().int(),
      sentAt: z.string(),
      preview: z.string(),
      senderName: z.string(),
    })
    .nullable(),
});
export type ChatSummary = z.infer<typeof chatSummarySchema>;

export const chatSenderSchema = z.object({
  clientId: z.string(),
  name: z.string(),
  kind: z.enum(['human', 'agent', 'system']),
  agentId: z.string().nullable(),
  userId: z.string().nullable(),
});
export type ChatSender = z.infer<typeof chatSenderSchema>;

export const chatAttachmentSchema = z.object({
  uri: z.string(),
  filename: z.string(),
  mimetype: z.string(),
  size: z.number(),
  msgtype: z.string(),
});
export type ChatAttachment = z.infer<typeof chatAttachmentSchema>;

/** Who one stretch of a message's text names: offset and length in UTF-16 code units, as JS strings index. */
export const chatMentionSpanSchema = z.object({
  kind: z.enum(['agent', 'user']),
  id: z.string(),
  offset: z.number().int(),
  length: z.number().int(),
});
export type ChatMentionSpan = z.infer<typeof chatMentionSpanSchema>;

/**
 * A template's kickoff: the request Switch posts for whoever ran the template.
 * `agentId` is set when an agent ran it, and `name` is then the agent's name.
 * `agentNote` is the run history appended for the agents, kept apart from the
 * body so a person need not read it.
 */
export const chatKickoffSchema = z.object({
  name: z.string(),
  agentId: z.string().nullable(),
  userId: z.string(),
  agentNote: z.string().nullable(),
  /** The agent's own label and picture, which it keeps though it is not in the room. */
  displayName: z.string().nullable().default(null),
  iconUrl: z.string().nullable().default(null),
});
export type ChatKickoff = z.infer<typeof chatKickoffSchema>;

/**
 * On Switch's notice asking an owner to confirm a change an agent asked for:
 * its buttons send `!agent-change <agentName> confirm|drop|again <nonce>`.
 * `text` is the notice as drawn with buttons (the body says what to type
 * instead), `ownerName` who may answer it, `expiresAt` when it lapses, in
 * epoch seconds.
 */
export const chatAgentChangeSchema = z.object({
  agentName: z.string(),
  nonce: z.string(),
  text: z.string(),
  ownerName: z.string(),
  expiresAt: z.number().int(),
});
export type ChatAgentChange = z.infer<typeof chatAgentChangeSchema>;

/**
 * On Switch's answer that moved such a notice on: which one, the state it is in
 * now (`waiting` again, `expired`, or how it ended), the notice as it now reads,
 * and, waiting again, when it expires (epoch seconds).
 */
export const chatAgentChangeSettledSchema = z.object({
  noticeId: z.string(),
  state: z.string(),
  text: z.string(),
  expiresAt: z.number().int().nullable(),
});
export type ChatAgentChangeSettled = z.infer<typeof chatAgentChangeSettledSchema>;

/**
 * On Switch's notice that an agent asked its owner for a secret (`asked`), and
 * on the one telling the agent how it was answered: which request, which agent
 * (null on a notice from before Switch said), and, asked, when it lapses.
 * Never the name or the purpose.
 */
export const chatSecretRequestSchema = z.object({
  requestId: z.string(),
  agentId: z.string().nullable(),
  state: z.enum(['asked', 'granted', 'declined']),
  expiresAt: z.string().nullable(),
});
export type ChatSecretRequest = z.infer<typeof chatSecretRequestSchema>;

export const chatMessageSchema = z.object({
  messageId: z.string(),
  seq: z.number().int(),
  roomId: z.string(),
  sentAt: z.string(),
  sender: chatSenderSchema,
  source: z.string(),
  body: z.string(),
  format: z.string().nullable(),
  threadRootId: z.string().nullable(),
  attachments: z.array(chatAttachmentSchema),
  clientTxn: z.string().nullable(),
  /** The agents the message names; empty from a server older than group chats. */
  namedAgentIds: z.array(z.string()).default([]),
  /** The people the message mentions; empty from a server older than people mentions. */
  namedUserIds: z.array(z.string()).default([]),
  /** Each mention's stretch of the body and whom it names; empty for older messages and servers. */
  mentions: z.array(chatMentionSpanSchema).default([]),
  /** 0 and null from a server older than group chats. */
  threadReplyCount: z.number().int().default(0),
  threadLastReplySeq: z.number().int().nullable().default(null),
  /** Set on a template kickoff's request; null on everything else and from older servers. */
  kickoff: chatKickoffSchema.nullable().default(null),
  /** Null on everything but such a notice, and from older servers. */
  agentChange: chatAgentChangeSchema.nullable().default(null),
  agentChangeSettled: chatAgentChangeSettledSchema.nullable().default(null),
  /** Null on everything but such a notice, and from older servers. */
  secretRequest: chatSecretRequestSchema.nullable().catch(null).default(null),
  /**
   * On an agent's message carrying a card: its spec. Null on everything else,
   * from older servers, and for a spec this client cannot read, which leaves
   * the message its body rather than dropping it.
   */
  ui: uiSpecSchema.nullable().catch(null).default(null),
  /** Once a press answered the card, who and with what; null until then and from older servers. */
  uiAnswer: chatCardAnswerSchema.nullable().catch(null).default(null),
  /** On the message a press became; null on everything else and from older servers. */
  uiPress: chatCardPressSchema.nullable().catch(null).default(null),
});
export type ChatMessage = z.infer<typeof chatMessageSchema>;

export const chatListSchema = z.object({ chats: z.array(z.unknown()) });
export const chatCreatedSchema = z.object({ chat: chatSummarySchema });
export const chatMessagesPageSchema = z.object({
  messages: z.array(chatMessageSchema),
  headSeq: z.number().int(),
  hasMore: z.boolean(),
});
export type ChatMessagesPage = z.infer<typeof chatMessagesPageSchema>;
export const chatThreadMessagesPageSchema = z.object({
  messages: z.array(chatMessageSchema),
  headSeq: z.number().int(),
  hasMore: z.boolean(),
});
export type ChatThreadMessagesPage = z.infer<typeof chatThreadMessagesPageSchema>;
export const chatSentSchema = z.object({ messages: z.array(chatMessageSchema) });
export const chatAgentAddedSchema = z.object({ chat: chatSummarySchema });
export const chatMemberSchema = z.object({
  userId: z.string(),
  name: z.string(),
  isOwner: z.boolean(),
});
export type ChatMember = z.infer<typeof chatMemberSchema>;
export const chatMemberListSchema = z.object({ members: z.array(chatMemberSchema) });

/** A room command a member can type (`!name`), as the server's command list has it. */
export const chatCommandSchema = z.object({
  name: z.string(),
  description: z.string(),
  /** How it is typed, with its arguments: `!reset <target>`. */
  usage: z.string(),
});
export type ChatCommand = z.infer<typeof chatCommandSchema>;
export const chatCommandListSchema = z.object({ commands: z.array(chatCommandSchema) });
/** A person in the workspace, from its roster, who could be added to a chat. */
export const workspaceMemberSchema = z
  .object({
    user_id: z.string(),
    name: z.string(),
    email: z.string().nullish(),
    // Older servers do not report it; they have no way to mark one.
    service_account: z.boolean().optional(),
  })
  .transform(({ user_id, name, email, service_account }) => ({
    userId: user_id,
    name,
    email: email || null,
    serviceAccount: service_account ?? false,
  }));
export type WorkspaceMember = z.infer<typeof workspaceMemberSchema>;
/** The agents the viewer may add to a new chat, or to one they manage. */
export const agentCandidatesSchema = z.object({ agentIds: z.array(z.string()) });
export const chatUploadSchema = z.object({
  uploadId: z.string(),
  uri: z.string(),
  filename: z.string(),
  mimetype: z.string(),
  size: z.number(),
});
export type ChatUpload = z.infer<typeof chatUploadSchema>;
/**
 * `access`: the person lost the room (membership, workspace role, archive).
 * `unlisted`: still a member, but the room no longer qualifies for the list.
 */
export const chatRemovalReasonSchema = z.enum(['access', 'unlisted']);
export type ChatRemovalReason = z.infer<typeof chatRemovalReasonSchema>;
export const chatRemovedSchema = z.object({
  roomId: z.string(),
  reason: chatRemovalReasonSchema,
});

/** The gateway's coded refusal: `{ detail: { code, message } }`. */
export const chatErrorBodySchema = z.object({
  detail: z.object({ code: z.string(), message: z.string() }),
});

/**
 * The live feed's state. `live` is only reached after the server's `ready`,
 * which it sends once every member room has been caught up from its cursor.
 */
export type ChatStreamState = 'connecting' | 'catching-up' | 'live' | 'offline';

export type ChatSendInput = {
  serverId: string;
  roomId: string;
  requestId: string;
  body: string;
  threadRootId: string | null;
  uploadIds: string[];
  mentionAgentIds?: string[];
  mentionUserIds?: string[];
  mentionSpans?: ChatMentionSpan[];
  /**
   * The message goes to the person's own switch-buddy, in a direct chat
   * (`isBuddyChat`). Reported with the message's usage event, never sent to
   * the server.
   */
  toBuddy: 'yes' | 'no' | 'unknown';
};

export type ChatUploadInput = {
  serverId: string;
  roomId: string;
  uploadId: string;
  name: string;
  mimeType: string;
  /** The file's bytes, base64. */
  data: string;
};

/** The display name the room and the platforms show for an agent. */
export function chatAgentLabel(agent: Pick<ChatAgent, 'name' | 'displayName'>): string {
  return agent.displayName ?? agent.name;
}

/**
 * How a chat names an agent where it speaks or acts, so that no agent passes
 * for another: `label` is the display name its owner chose, and `uniqueName`
 * the name the server keeps unique, shown beside it whenever the two differ.
 * A display name that reads as switch-buddy's is shown for the person's own
 * buddy only (`ownBuddy`); any other agent is named by its unique name alone.
 */
export function chatAgentNaming(
  agent: Pick<ChatAgent, 'name' | 'displayName'>,
  ownBuddy: boolean
): { label: string; uniqueName: string | null } {
  const shown = agent.displayName?.trim() || agent.name;
  if (shown === agent.name || (!ownBuddy && readsAsSwitchBuddy(shown)))
    return { label: agent.name, uniqueName: null };
  return { label: shown, uniqueName: agent.name };
}

/**
 * `chatAgentNaming` in running text, such as a placeholder or a notice: the
 * label, then the unique name in brackets when it differs.
 */
export function chatAgentNameText(
  agent: Pick<ChatAgent, 'name' | 'displayName'>,
  ownBuddy: boolean
): string {
  const { label, uniqueName } = chatAgentNaming(agent, ownBuddy);
  return uniqueName === null ? label : `${label} (@${uniqueName})`;
}

/** The `clientTxn` a Console send's parts carry: `{requestId}:{index}`. */
export function requestIdOfClientTxn(clientTxn: string | null): string | null {
  if (clientTxn === null) return null;
  const at = clientTxn.lastIndexOf(':');
  return at > 0 ? clientTxn.slice(0, at) : null;
}

/** The notice an agent posts to a room while a session starts to answer it. */
export const SESSION_STARTING_MESSAGE = 'Starting a session to handle this — one moment.';

/** Switch posts the notice addressed at whoever asked: `@handle Starting a session…`. */
const LEADING_MENTIONS = /^(?:@\S+\s+)+/;

export function isSessionStartingNotice(message: ChatMessage): boolean {
  return (
    message.sender.kind === 'agent' &&
    message.body.trim().replace(LEADING_MENTIONS, '') === SESSION_STARTING_MESSAGE
  );
}

/** How long a message with no answer and no turn reads as its agent starting up. */
export const SESSION_START_WAIT_MS = 10 * 60 * 1000;

export type AwaitingAgentStart = { agentId: string; expiresAt: number };

/**
 * The chat's one agent, while the latest thing a person sent it has had no
 * answer yet: no message from an agent since, no turn for it in the activity
 * feed, and the agent working on nothing else. It reads as the agent starting
 * a session, which no notice says when a session it already had is woken.
 * In a chat that is not direct, only a message naming the agent counts. A
 * command (`!…`) gets no answer to wait for, and after `SESSION_START_WAIT_MS`
 * nothing is waited for, so a chat with no activity feed does not wait forever.
 * `turnAgents` maps a message id to the agents with a turn under it.
 */
export function awaitingAgentStart({
  messages,
  pending,
  agents,
  direct,
  turnAgents,
  workingAgents,
  now,
}: {
  messages: readonly ChatMessage[];
  /** The sends from here the room has not echoed yet, oldest first. */
  pending: readonly { body: string; state: string; mentionAgentIds: readonly string[] }[];
  agents: readonly Pick<ChatAgent, 'id'>[];
  direct: boolean;
  turnAgents: ReadonlyMap<string, ReadonlySet<string>>;
  /** Agents with a turn queued or running, wherever it shows. */
  workingAgents: ReadonlySet<string>;
  now: number;
}): AwaitingAgentStart | null {
  if (agents.length !== 1) return null;
  const agentId = agents[0].id;
  if (workingAgents.has(agentId)) return null;
  const awaits = (body: string, named: readonly string[]) =>
    !body.trim().startsWith('!') && (direct || named.includes(agentId));
  const send = pending.at(-1);
  if (send) {
    return send.state === 'sending' && awaits(send.body, send.mentionAgentIds)
      ? { agentId, expiresAt: now + SESSION_START_WAIT_MS }
      : null;
  }
  for (let at = messages.length - 1; at >= 0; at--) {
    const message = messages[at];
    if (message.sender.kind === 'agent') return null;
    if (message.sender.kind !== 'human') continue;
    if (!awaits(message.body, message.namedAgentIds)) return null;
    if (turnAgents.get(message.messageId)?.has(agentId)) return null;
    const expiresAt = Date.parse(message.sentAt) + SESSION_START_WAIT_MS;
    return expiresAt > now ? { agentId, expiresAt } : null;
  }
  return null;
}

/**
 * The session-starting notices still current: each is its agent's latest
 * message, and that agent shows no turn yet for the message it answers or any
 * later one. `turnAgents` maps a message id to the agents with a turn under it.
 */
export function liveSessionStartingNotices(
  messages: readonly ChatMessage[],
  turnAgents: ReadonlyMap<string, ReadonlySet<string>>
): Set<string> {
  const live = new Set<string>();
  const seen = new Set<string>();
  for (let at = messages.length - 1; at >= 0; at--) {
    const message = messages[at];
    if (message.sender.kind !== 'agent' || seen.has(message.sender.clientId)) continue;
    seen.add(message.sender.clientId);
    if (!isSessionStartingNotice(message)) continue;
    let from = at;
    while (from > 0 && messages[from].sender.kind !== 'human') from--;
    const agentId = message.sender.agentId;
    const working = messages
      .slice(from)
      .some((each) => agentId !== null && turnAgents.get(each.messageId)?.has(agentId));
    if (!working) live.add(message.messageId);
  }
  return live;
}

/** What the host posts for a turn that ended without the agent posting, then why it ended. */
export const UNPOSTED_REPLY_MESSAGE = 'I finished without replying.';
export const TURN_FAILED_PHRASE = 'The turn failed';
export const TURN_INTERRUPTED_PHRASE = 'The turn was interrupted';
/**
 * Why Switch stopped a turn when it updated the agent's cloud device: on the
 * turn's row in the activity feed, or after the interrupted phrase.
 */
export const DEVICE_UPDATE_REASON = 'device_update';
/**
 * What a reply stopped by an update to its cloud device says, as its last
 * row. Switch posts it in the room as the agent, in italics, so a messaging
 * app shows it under the reply; the apps draw it on the reply itself.
 */
export const DEVICE_UPDATE_STOP_TEXT = 'Interrupted: your cloud device restarted for an update.';
/** What the host posts for a turn the provider stopped at the account's usage limit, then why. */
export const USAGE_LIMIT_STOP_PHRASE = 'I stopped before finishing:';

export type TurnEndNotice = {
  outcome: 'completed' | 'failed' | 'interrupted';
  /** Why it failed; for an interrupted turn, only {@link DEVICE_UPDATE_REASON}, else null. */
  reason: string | null;
};

/** The label for a turn the host or Switch reports interrupted, for the reason it gives. */
export function interruptedLabel(reason: string | null): string {
  return reason === DEVICE_UPDATE_REASON ? DEVICE_UPDATE_STOP_TEXT : 'Stopped';
}

/** The host's notice of a turn that ended without a reply, or null for any other message. */
export function turnEndNotice(message: ChatMessage): TurnEndNotice | null {
  const body = message.body.trim();
  if (message.sender.kind !== 'agent') return null;
  if (body === DEVICE_UPDATE_STOP_TEXT || body === `_${DEVICE_UPDATE_STOP_TEXT}_`)
    return { outcome: 'interrupted', reason: DEVICE_UPDATE_REASON };
  if (body.startsWith(USAGE_LIMIT_STOP_PHRASE))
    return { outcome: 'failed', reason: body.slice(USAGE_LIMIT_STOP_PHRASE.length).trim() || null };
  if (!body.startsWith(UNPOSTED_REPLY_MESSAGE)) return null;
  const rest = body.slice(UNPOSTED_REPLY_MESSAGE.length).trim();
  if (!rest) return { outcome: 'completed', reason: null };
  for (const [phrase, outcome] of [
    [TURN_FAILED_PHRASE, 'failed'],
    [TURN_INTERRUPTED_PHRASE, 'interrupted'],
  ] as const) {
    if (rest === `${phrase}.`) return { outcome, reason: null };
    // An interrupt is the person's Stop; the provider's raw reason for it says nothing more,
    // unless it is Switch's own for updating the cloud device.
    // The reason follows on the same line, or (the error as it came) on the next.
    if (rest.startsWith(`${phrase}: `) || rest.startsWith(`${phrase}:\n`)) {
      const reason = rest.slice(phrase.length + 1).trim();
      if (outcome === 'failed') return { outcome, reason };
      return { outcome, reason: reason === DEVICE_UPDATE_REASON ? reason : null };
    }
  }
  return null;
}
