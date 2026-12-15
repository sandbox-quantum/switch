import type {
  ChatActivityTarget,
  ChatApproval,
  ChatApprovalAnswer,
  ChatControlCommand,
  RoomActivity,
} from '@switch-console/chat-ui/contracts/activity';
import type {
  ChatCommand,
  ChatMember,
  ChatMessage,
  ChatMessagesPage,
  ChatReaction,
  ChatSendInput,
  ChatSummary,
  ChatUpload,
  ChatUploadInput,
  WorkspaceMember,
} from '@switch-console/chat-ui/contracts/chats';
import { listManagedAgentRecords } from '@main/core/agent-migration/managed-agents-store';
import { getAgentLocation } from '@main/core/agents/agent-location';
import { getAgents } from '@main/core/agents/getAgents';
import { agentPlacements } from '@main/core/sdk-host/connection-health';
import { localWatcherControl } from '@main/core/sdk-host/local-host';
import { withSidecar } from '@main/core/sdk-host/sidecar-control';
import { deleteRoom, fetchMe } from '@main/core/switch-servers/gateway-client';
import { getServer } from '@main/core/switch-servers/servers-store';
import { trackEvent } from '@main/core/telemetry/telemetry-service';
import { withServerWorkspaceSession } from '@main/core/workspaces/workspace-session';
import { requireWorkspaceForServer } from '@main/core/workspaces/workspaces-store';
import { log } from '@main/lib/logger';
import type { RoomAccess, SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { createRPCController } from '@shared/lib/ipc/rpc';
import { type ActivityDeps, resolveChatActivity } from './activity';
import {
  connectChatStream,
  disconnectChatStream,
  resetChatStream,
  resyncChatStream,
} from './chat-streams';
import { type ChatCallEmit, chatMessageShape, reportingChatCallOn } from './chat-telemetry';
import { generateChatTitle } from './chat-title';
import {
  addChatAgent,
  addChatMember,
  answerChatApproval,
  archiveChat,
  createChat,
  fetchChatMedia,
  fetchChatMessages,
  fetchRoomActivity,
  fetchThreadMessages,
  listChatCommands,
  listChatMembers,
  listArchivedChats,
  listChats,
  listWorkspaceMembers,
  listAgentCandidates,
  removeChatAgent,
  removeChatMember,
  markChatRead,
  pressChatCard,
  renameChat,
  sendChatControl,
  sendChatMessage,
  toggleMessageReaction,
  unarchiveChat,
  uploadChatAttachment,
  warmChatAgent,
} from './gateway';
import { saveChatAttachment } from './save-attachment';

const onServer = withServerWorkspaceSession;

/** Short-lived reads repeated by every chat opened. */
const CACHE_MS = 10_000;
const cache = new Map<string, { at: number; value: Promise<unknown> }>();
function cached<T>(key: string, read: () => Promise<T>): Promise<T> {
  const hit = cache.get(key);
  if (hit && Date.now() - hit.at < CACHE_MS) return hit.value as Promise<T>;
  const value = read();
  value.catch(() => {
    if (cache.get(key)?.value === value) cache.delete(key);
  });
  cache.set(key, { at: Date.now(), value });
  return value;
}

function dropServerCaches(serverId: string): void {
  for (const key of [...cache.keys()]) if (key.startsWith(`${serverId}:`)) cache.delete(key);
}

const activityDeps: ActivityDeps = {
  localAgents: async (serverId) => {
    const moved = new Set((await listManagedAgentRecords()).map((record) => record.agentId));
    const linked = (await getAgents()).filter(
      (agent) => agent.serverId === serverId && agent.switchAgentId && !moved.has(agent.id)
    );
    return Promise.all(
      linked.map(async (agent) => ({
        id: agent.id,
        switchAgentId: agent.switchAgentId!,
        ssh: Boolean((await getAgentLocation(agent)).sshHost),
      }))
    );
  },
  placements: (serverId, consoleAgentId) => agentPlacements(serverId, consoleAgentId),
};

/**
 * Asks the agent's host to start the session a message to the room would
 * start, ahead of the message: a local or SSH host directly, any other
 * through core, which tells the agent's controller — unless `throughCore` is
 * false because core already did when it created the chat. A failure is
 * logged, never thrown, so it cannot get in the way of the chat.
 */
async function warmChat(
  params: { serverId: string; agentId: string; roomId: string },
  throughCore: boolean
) {
  const { serverId, agentId, roomId } = params;
  try {
    const local = (await activityDeps.localAgents(serverId)).find(
      (agent) => agent.switchAgentId === agentId
    );
    if (!local) {
      if (throughCore) await onServer(serverId, (server) => warmChatAgent(server, roomId, agentId));
      return;
    }
    await (local.ssh
      ? withSidecar(local.id, (client) => client.warm(roomId))
      : localWatcherControl(agentId).warm(roomId));
  } catch (error) {
    log.warn('Could not warm the agent’s session for a chat; its first message starts it', {
      serverId,
      agentId,
      roomId,
      error: String(error),
    });
  }
}

/**
 * A chat call on the server that is reported to telemetry once it settles.
 * `requestId` is the call's idempotency key, or null for a call without one.
 */
function reported<T>(
  serverId: string,
  requestId: string | null,
  run: (server: SwitchServer) => Promise<T>,
  emit: ChatCallEmit<T>
): Promise<T> {
  return reportingChatCallOn({ onServer, getServer }, serverId, requestId, run, emit);
}

/**
 * The signed-in person's chats on a server: rooms they are a member of, read
 * and written through the gateway's `/chats` routes, kept live by one feed
 * per server and tenant. Sending only ever posts to the room — routing,
 * waking and starting a session belong to the agent's host.
 */
export const chatsController = createRPCController({
  /** Start (or keep) the server's live feed for the window's tenant; returns its state. */
  connect: (serverId: string) => connectChatStream(serverId),
  disconnect: (serverId: string) => {
    disconnectChatStream(serverId);
  },
  resync: (serverId: string) => {
    resyncChatStream(serverId);
  },
  /** Drop everything held for the server, as on sign-out. */
  reset: (serverId: string) => {
    dropServerCaches(serverId);
    resetChatStream(serverId);
  },
  /** Who the person is on the server, and the tenant the chats belong to. */
  identity: async (serverId: string): Promise<{ userId: string; tenantId: string | null }> => {
    const workspace = await requireWorkspaceForServer(serverId);
    const me = await cached(`${serverId}:me`, () => onServer(serverId, fetchMe));
    return { userId: me.id, tenantId: workspace.tenantId };
  },
  list: (serverId: string): Promise<ChatSummary[]> => onServer(serverId, listChats),
  listArchived: (serverId: string): Promise<ChatSummary[]> => onServer(serverId, listArchivedChats),
  /** `greeting`: what the chat's one agent, the caller's own, says as it joins, in place of its usual line. */
  create: async (params: {
    serverId: string;
    agentIds?: string[];
    memberUserIds?: string[];
    name: string | null;
    requestId: string;
    greeting: string | null;
    /** Open the chat in this messaging app connection instead of in Switch. */
    bridgeId?: string | null;
    kind?: 'group';
    resumeOnly?: boolean;
    /** Pre-seeded Buddy preset chat: skip chat_created telemetry and eager warmup. */
    preset?: boolean;
    /** The room's own settings, as the New room dialog offers them. */
    description?: string;
    instructions?: string;
    groupId?: string | null;
    access?: RoomAccess | null;
  }): Promise<ChatSummary> => {
    const agentIds = params.agentIds ?? [];
    const asked = {
      agent_count: agentIds.length,
      person_count: params.memberUserIds?.length ?? 0,
      on_messaging_app: Boolean(params.bridgeId),
    };
    const chat = await (params.resumeOnly || params.preset
      ? onServer(params.serverId, (server) => createChat(server, params))
      : reported(
          params.serverId,
          params.requestId,
          (server) => createChat(server, params),
          (outcome, made, about) =>
            trackEvent(
              'chat_created',
              {
                ...outcome,
                ...asked,
                kind:
                  made === null ? 'unknown' : made.channelType === 'direct' ? 'direct' : 'group',
              },
              about
            )
        ));
    // A group's agent answers only when mentioned, and seeded presets stay cold until opened.
    if (agentIds.length === 1 && params.kind !== 'group' && !params.preset)
      void warmChat(
        { serverId: params.serverId, agentId: agentIds[0], roomId: chat.roomId },
        false
      );
    return chat;
  },
  addAgent: (params: { serverId: string; roomId: string; agentId: string }): Promise<ChatSummary> =>
    reported(
      params.serverId,
      null,
      (server) => addChatAgent(server, params.roomId, params.agentId),
      (outcome, _result, about) =>
        trackEvent(
          'chat_member_changed',
          { ...outcome, change: 'added', member_kind: 'agent' },
          about
        )
    ),
  removeAgent: (params: { serverId: string; roomId: string; agentId: string }): Promise<void> =>
    reported(
      params.serverId,
      null,
      (server) => removeChatAgent(server, params.roomId, params.agentId),
      (outcome, _result, about) =>
        trackEvent(
          'chat_member_changed',
          { ...outcome, change: 'removed', member_kind: 'agent' },
          about
        )
    ),
  members: (serverId: string, roomId: string): Promise<ChatMember[]> =>
    onServer(serverId, (server) => listChatMembers(server, roomId)),
  /** The room commands a member can type here, for the composer's `!` list. */
  commands: (serverId: string, roomId: string): Promise<ChatCommand[]> =>
    onServer(serverId, (server) => listChatCommands(server, roomId)),
  addMember: (params: {
    serverId: string;
    roomId: string;
    userId: string;
  }): Promise<ChatMember[]> =>
    reported(
      params.serverId,
      null,
      (server) => addChatMember(server, params.roomId, params.userId),
      (outcome, _result, about) =>
        trackEvent(
          'chat_member_changed',
          { ...outcome, change: 'added', member_kind: 'person' },
          about
        )
    ),
  removeMember: (params: { serverId: string; roomId: string; userId: string }): Promise<void> =>
    reported(
      params.serverId,
      null,
      (server) => removeChatMember(server, params.roomId, params.userId),
      (outcome, _result, about) =>
        trackEvent(
          'chat_member_changed',
          { ...outcome, change: 'removed', member_kind: 'person' },
          about
        )
    ),
  /** The people of a workspace on the server, who a chat can be opened to. */
  workspaceMembers: (params: { serverId: string; tenantId: string }): Promise<WorkspaceMember[]> =>
    onServer(params.serverId, (server) => listWorkspaceMembers(server, params.tenantId)),
  /** The agents the viewer may add to a new chat (`roomId` null) or to that chat. */
  agentCandidates: (params: {
    serverId: string;
    roomId: string | null;
    /** For a new chat, the group it will be filed in. */
    groupId?: string | null;
  }): Promise<string[]> =>
    onServer(params.serverId, (server) =>
      listAgentCandidates(server, params.roomId, params.groupId ?? null)
    ),
  markRead: (params: { serverId: string; roomId: string; seq: number }): Promise<void> =>
    onServer(params.serverId, (server) => markChatRead(server, params.roomId, params.seq)),
  messages: (params: {
    serverId: string;
    roomId: string;
    beforeSeq: number | null;
    limit: number;
  }): Promise<ChatMessagesPage> =>
    onServer(params.serverId, (server) =>
      fetchChatMessages(server, params.roomId, {
        beforeSeq: params.beforeSeq,
        limit: Math.min(200, Math.max(1, params.limit)),
      })
    ),
  send: (input: ChatSendInput): Promise<ChatMessage[]> => {
    // The input crosses IPC unvalidated, so absent fields must not throw here.
    const shape = chatMessageShape(input);
    return reported(
      input.serverId,
      input.requestId,
      (server) =>
        sendChatMessage(server, input.roomId, {
          requestId: input.requestId,
          body: input.body,
          threadRootId: input.threadRootId,
          uploadIds: input.uploadIds,
          mentionAgentIds: input.mentionAgentIds,
          mentionUserIds: input.mentionUserIds,
          mentionSpans: input.mentionSpans,
        }),
      (outcome, _result, about) => trackEvent('chat_message_sent', { ...outcome, ...shape }, about)
    );
  },
  /** Press a Button on an agent's card; the message the press was posted as. */
  press: (params: {
    serverId: string;
    roomId: string;
    requestId: string;
    cardId: string;
    buttonId: string;
  }): Promise<ChatMessage[]> =>
    onServer(params.serverId, (server) =>
      pressChatCard(server, params.roomId, {
        requestId: params.requestId,
        cardId: params.cardId,
        buttonId: params.buttonId,
      })
    ),
  toggleReaction: (params: {
    serverId: string;
    roomId: string;
    messageId: string;
    emoji: string;
  }): Promise<ChatReaction[]> =>
    onServer(params.serverId, async (server) => {
      const res = await toggleMessageReaction(
        server,
        params.roomId,
        params.messageId,
        params.emoji
      );
      return res.reactions;
    }),
  threadMessages: (params: {
    serverId: string;
    roomId: string;
    rootId: string;
    beforeSeq: number | null;
    limit: number;
  }): Promise<ChatMessage[]> =>
    onServer(params.serverId, async (server) => {
      const page = await fetchThreadMessages(server, params.roomId, params.rootId, {
        beforeSeq: params.beforeSeq,
        limit: Math.min(200, Math.max(1, params.limit)),
      });
      return page.messages;
    }),
  upload: (input: ChatUploadInput): Promise<ChatUpload> =>
    onServer(input.serverId, (server) =>
      uploadChatAttachment(server, input.roomId, {
        uploadId: input.uploadId,
        name: input.name,
        mimeType: input.mimeType,
        bytes: Buffer.from(input.data, 'base64'),
      })
    ),
  /** A room attachment's bytes, base64, for display. */
  media: async (params: {
    serverId: string;
    roomId: string;
    uri: string;
  }): Promise<{ mimeType: string; data: string }> => {
    const media = await onServer(params.serverId, (server) =>
      fetchChatMedia(server, params.roomId, params.uri)
    );
    return { mimeType: media.mimeType, data: Buffer.from(media.bytes).toString('base64') };
  },
  /**
   * Save a room attachment where the person picks: the saved path, or null
   * when they cancel. The dialog is open before the workspace session is
   * taken, so a dialog left open holds up nothing else on the server.
   */
  saveAttachment: (params: {
    serverId: string;
    roomId: string;
    uri: string;
    filename: string;
  }): Promise<string | null> =>
    saveChatAttachment(params.filename, async () => {
      const media = await onServer(params.serverId, (server) =>
        fetchChatMedia(server, params.roomId, params.uri)
      );
      return media.bytes;
    }),
  archive: (serverId: string, roomId: string): Promise<void> =>
    onServer(serverId, (server) => archiveChat(server, roomId)),
  unarchive: (serverId: string, roomId: string): Promise<void> =>
    onServer(serverId, (server) => unarchiveChat(server, roomId)),
  delete: (serverId: string, roomId: string): Promise<void> =>
    onServer(serverId, async (server) => {
      await deleteRoom(server, roomId);
    }),
  rename: (serverId: string, roomId: string, name: string): Promise<void> =>
    onServer(serverId, (server) => renameChat(server, roomId, name)),
  /** A short chat name from its first message, from the user's local Claude CLI. */
  title: (message: string): Promise<string> => generateChatTitle(message),
  /**
   * Where the agent's session for the chat runs, as seen from this machine.
   * Changes follow on the room health channel.
   */
  activity: (params: {
    serverId: string;
    agentId: string;
    roomId: string;
  }): Promise<ChatActivityTarget> => resolveChatActivity(activityDeps, params),
  /** Start the agent's session for an existing chat reopened empty; creating a chat starts it already. */
  warm: (params: { serverId: string; agentId: string; roomId: string }): Promise<void> =>
    warmChat(params, true),
  /** The room's turn steps and approval requests; changes follow on the activity channels. */
  roomActivity: (serverId: string, roomId: string): Promise<RoomActivity> =>
    onServer(serverId, (server) => fetchRoomActivity(server, roomId)),
  /** Post Stop, Reset or Compact for an agent; the command id its reply threads under. */
  control: (params: {
    serverId: string;
    roomId: string;
    requestId: string;
    agentId: string;
    command: ChatControlCommand;
    messageId: string | null;
  }): Promise<string> =>
    reported(
      params.serverId,
      params.requestId,
      (server) =>
        sendChatControl(server, params.roomId, {
          requestId: params.requestId,
          agentId: params.agentId,
          command: params.command,
          messageId: params.messageId,
        }),
      (outcome, _result, about) =>
        trackEvent('chat_control_sent', { ...outcome, command: params.command }, about)
    ),
  answerApproval: (params: {
    serverId: string;
    agentId: string;
    sessionId: string;
    requestId: string;
    answer: ChatApprovalAnswer;
  }): Promise<ChatApproval> =>
    reported(
      params.serverId,
      `${params.agentId}:${params.sessionId}:${params.requestId}`,
      (server) => answerChatApproval(server, params, params.answer),
      (outcome, _result, about) => trackEvent('chat_approval_answered', outcome, about)
    ),
});
