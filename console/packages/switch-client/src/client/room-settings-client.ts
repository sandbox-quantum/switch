import type {
  AgentModelOption,
  ChannelRetirement,
  LinkedRoom,
  RetireOutcome,
  RoomChanges,
  RoomDocument,
  RoomGroup,
  RoomResource,
  RoomResourceKind,
  RoomRole,
  RoomRouting,
  RoomRoutingChange,
  RoomRoutingState,
  RoomTriageState,
  RoutingAgent,
  RoutingMode,
  RoutingSource,
  RoomRoleInput,
  RoomSchedule,
  RoomScheduleDraft,
  RoomSettingsDetail,
  RoomAgentSettings,
  RoomSettingField,
} from '../contracts/room-settings';

export type RoomSettingsRequest = { method?: string; body?: unknown };

export type RoomSettingsClientDeps = {
  /**
   * Calls a gateway route (`/rooms/...`) as the signed-in person and returns
   * its answer, throwing for a refusal or an unreachable server.
   */
  call: (path: string, request: RoomSettingsRequest) => Promise<Response>;
};

type RoleJson = { name: string; instructions: string; exclusive: boolean; held_by?: string[] };

/** The gateway's older auto-route status, still sent beside `routing`; read for whether Auto-route can act. */
export type RoomAutoRouteJson = {
  available: boolean;
  reason: string | null;
  fallback_agent: string | null;
  fallback_agent_name?: string | null;
};

/** The gateway's room `routing`. */
export type RoomRoutingJson = {
  mode: RoutingMode;
  agent: RoutingAgent | null;
  source: RoutingSource;
  fallback_agent: RoutingAgent | null;
};

/** The gateway's `RoomDetail`, as far as a room's settings read it. */
type RoomJson = {
  id: string;
  name: string;
  description: string;
  instructions?: string | null;
  agent_ids?: string[];
  agent_room_settings?: Record<string, RoomAgentSettings>;
  agent_settings_editable?: string[];
  agent_settings_fields?: Record<string, RoomSettingField[]>;
  agent_settings_models?: Record<string, AgentModelOption[]>;
  bridge_id?: string | null;
  bridge_type?: string | null;
  bridge_display_name: string | null;
  is_console_chat?: boolean;
  archived: boolean;
  freeze?: object | null;
  created_at: string;
  owner_name?: string | null;
  viewer_is_room_admin?: boolean;
  read_visibility?: string;
  group_id?: string | null;
  group_name?: string | null;
  linked_channel_name?: string | null;
  external_channel_id?: string | null;
  transport_room_id?: string | null;
  channel_on_delete?: ChannelRetirement | null;
  roles?: RoleJson[];
  auto_route?: RoomAutoRouteJson | null;
  routing?: RoomRoutingJson | null;
  can_write: boolean;
  can_change_members: boolean;
  can_invite_agents: boolean;
  can_add_people: boolean;
  can_attach: boolean;
  can_remove_members: boolean;
  can_manage: boolean;
  can_archive: boolean;
  can_manage_admins: boolean;
  can_unlink: boolean;
  can_claim_ownership?: boolean;
  can_attach_skills?: boolean | null;
};

type ScheduleJson = {
  id: string;
  author_id: string;
  author_agent_id?: string | null;
  agent_ids: string[];
  text: string;
  cron: string | null;
  run_at: string | null;
  timezone: string;
  paused: boolean;
  next_run_at: string | null;
  last_run_at: string | null;
};

type ResourceJson = {
  id: string;
  name: string;
  description: string;
  type?: string;
  type_display_name?: string | null;
  value?: { urls?: unknown };
  packages?: string[];
  scope?: 'global' | 'room';
  created_by_agent_name?: string | null;
  can_remove?: boolean;
  content?: string;
  owner_id?: string | null;
  read_visibility?: string;
  can_read?: boolean;
};

/** The gateway's `RoomDocumentDetail`, as far as a document's page reads it. */
type RoomDocumentJson = {
  id: string;
  name: string;
  description: string;
  content: string;
  instructions: string;
  scope: 'global' | 'room';
  created_by_agent_name?: string | null;
  can_remove: boolean;
};

type LinkedRoomJson = {
  target_room_id: string;
  target_room_name: string;
  target_room_description: string;
  label: string;
};

function role(json: RoleJson): RoomRole {
  return {
    name: json.name,
    instructions: json.instructions,
    exclusive: json.exclusive,
    heldBy: json.held_by ?? [],
  };
}

/** A room's routing as a routing write answers for it. */
export function roomRoutingState(json: RoomRoutingJson): RoomRoutingState {
  return {
    mode: json.mode,
    agent: json.agent ? { id: json.agent.id, name: json.agent.name } : null,
    source: json.source,
    fallbackAgent: json.fallback_agent
      ? { id: json.fallback_agent.id, name: json.fallback_agent.name }
      : null,
  };
}

/** The triage agent and whether Auto-route can act, from the gateway's auto-route status. */
export function roomTriageState(json: RoomAutoRouteJson): RoomTriageState {
  return {
    fallbackAgent: json.fallback_agent
      ? { id: json.fallback_agent, name: json.fallback_agent_name ?? json.fallback_agent }
      : null,
    autoRouteAvailable: json.available,
    autoRouteReason: json.reason,
  };
}

/** A room's routing as the room's detail carries it, with its auto-route status beside it. */
export function roomRouting(
  json: RoomRoutingJson,
  autoRoute: RoomAutoRouteJson | null | undefined
): RoomRouting {
  return {
    ...roomRoutingState(json),
    // A server that leaves the status out says nothing against it.
    autoRouteAvailable: autoRoute?.available ?? true,
    autoRouteReason: autoRoute?.reason ?? null,
  };
}

export function roomSettingsDetail(json: RoomJson): RoomSettingsDetail {
  return {
    id: json.id,
    name: json.name,
    description: json.description,
    instructions: json.instructions ?? null,
    agentIds: json.agent_ids ?? [],
    agentRoomSettings: json.agent_room_settings,
    agentSettingsEditable: json.agent_settings_editable,
    agentSettingsFields: json.agent_settings_fields,
    agentSettingsModels: json.agent_settings_models,
    bridgeId: json.bridge_id ?? null,
    bridgeType: json.bridge_type ?? null,
    bridgeDisplayName: json.bridge_display_name,
    isConsoleChat: json.is_console_chat ?? false,
    archived: json.archived,
    ...(json.freeze !== undefined ? { frozen: json.freeze !== null } : {}),
    createdAt: json.created_at,
    ownerName: json.owner_name ?? null,
    viewerIsRoomAdmin: json.viewer_is_room_admin ?? false,
    // The narrower of the two for anything else.
    readVisibility: json.read_visibility === 'public' ? 'public' : 'private',
    groupId: json.group_id ?? null,
    groupName: json.group_name ?? null,
    linkedChannelName: json.linked_channel_name ?? null,
    externalChannelId: json.external_channel_id ?? null,
    transportRoomId: json.transport_room_id ?? null,
    channelOnDelete: json.channel_on_delete,
    roles: (json.roles ?? []).map(role),
    ...(json.routing ? { routing: roomRouting(json.routing, json.auto_route) } : {}),
    // The server's own answers, by the rules its routes enforce.
    permissions: {
      canWrite: json.can_write,
      canChangeMembers: json.can_change_members,
      canInviteAgents: json.can_invite_agents,
      canAddPeople: json.can_add_people,
      canAttach: json.can_attach,
      canRemoveMembers: json.can_remove_members,
      canManage: json.can_manage,
      canArchive: json.can_archive,
      canManageAdmins: json.can_manage_admins,
      canUnlink: json.can_unlink,
      ...(typeof json.can_claim_ownership === 'boolean'
        ? { canClaimOwnership: json.can_claim_ownership }
        : {}),
      ...(typeof json.can_attach_skills === 'boolean'
        ? { canAttachSkills: json.can_attach_skills }
        : {}),
    },
  };
}

function schedule(json: ScheduleJson): RoomSchedule {
  return {
    id: json.id,
    authorId: json.author_id,
    authorAgentId: json.author_agent_id ?? null,
    agentIds: json.agent_ids,
    text: json.text,
    cron: json.cron,
    runAt: json.run_at,
    timezone: json.timezone,
    paused: json.paused,
    nextRunAt: json.next_run_at,
    lastRunAt: json.last_run_at,
  };
}

function resource(kind: RoomResourceKind, json: ResourceJson): RoomResource {
  const urls = Array.isArray(json.value?.urls)
    ? json.value.urls.filter((url): url is string => typeof url === 'string')
    : [];
  return {
    id: json.id,
    kind,
    name: json.name,
    description: json.description,
    typeLabel: kind === 'references' ? (json.type_display_name ?? json.type ?? null) : null,
    urls,
    roomScoped: json.scope === 'room',
    createdByAgentName: json.created_by_agent_name ?? null,
    packageIds: json.packages ?? [],
    ...(json.can_remove !== undefined ? { canRemove: json.can_remove } : {}),
    ...(kind === 'documents' && typeof json.content === 'string' ? { content: json.content } : {}),
    ownerId: json.owner_id ?? null,
    readVisibility: json.read_visibility === 'public' ? 'public' : 'private',
    ...(json.can_read !== undefined ? { canRead: json.can_read } : {}),
  };
}

const roomPath = (roomId: string) => `/rooms/${encodeURIComponent(roomId)}`;
const segment = encodeURIComponent;

/**
 * The gateway's room routes a room's settings and resources use, called as
 * the signed-in person, each answer read into the room-settings contract.
 */
export function createRoomSettingsClient({ call }: RoomSettingsClientDeps) {
  async function json<T>(path: string, request: RoomSettingsRequest = {}): Promise<T> {
    return (await (await call(path, request)).json()) as T;
  }
  const room = async (path: string, request: RoomSettingsRequest = {}) =>
    roomSettingsDetail(await json<RoomJson>(path, request));
  const roles = async (path: string, request: RoomSettingsRequest = {}) =>
    (await json<RoleJson[]>(path, request)).map(role);
  const scheduleBody = (draft: RoomScheduleDraft) => ({
    agent_ids: draft.agentIds,
    text: draft.text,
    cron: draft.cron,
    run_at: draft.runAt,
    timezone: draft.timezone,
  });
  const schedulePath = (roomId: string, scheduleId: string) =>
    `${roomPath(roomId)}/schedules/${segment(scheduleId)}`;

  return {
    getRoom: (roomId: string) => room(roomPath(roomId)),
    updateRoom: (roomId: string, changes: RoomChanges) => {
      const { readVisibility, ...fields } = changes;
      return room(roomPath(roomId), {
        method: 'PATCH',
        body: {
          ...fields,
          ...(readVisibility === 'private'
            ? { read_visibility: 'private', write_visibility: 'private' }
            : readVisibility === 'public'
              ? { read_visibility: 'public' }
              : {}),
        },
      });
    },
    syncRoomName: (roomId: string) => room(`${roomPath(roomId)}/sync-name`, { method: 'POST' }),
    claimOwnership: (roomId: string) =>
      room(`${roomPath(roomId)}/claim-ownership`, { method: 'POST' }),
    setAgentRoomSettings: (roomId: string, agentId: string, settings: RoomAgentSettings) =>
      room(`${roomPath(roomId)}/agents/${encodeURIComponent(agentId)}/settings`, {
        method: 'PUT',
        body: settings,
      }),
    setGroup: (roomId: string, groupId: string | null) =>
      room(`${roomPath(roomId)}/group`, { method: 'PUT', body: { group_id: groupId } }),
    setArchived: (roomId: string, archived: boolean) =>
      room(`${roomPath(roomId)}/${archived ? 'archive' : 'unarchive'}`, { method: 'POST' }),
    /**
     * Sets the room's routing mode, or returns it to the workspace default
     * (`PUT /rooms/{id}/routing`), answering with the routing as it now stands.
     */
    setRouting: async (roomId: string, change: RoomRoutingChange) =>
      roomRoutingState(
        await json<RoomRoutingJson>(`${roomPath(roomId)}/routing`, {
          method: 'PUT',
          body: { mode: change.mode, agent: change.agent },
        })
      ),
    /** Names the room's triage agent for Auto-route, or nobody (`PUT /rooms/{id}/auto-route`). */
    setTriageAgent: async (roomId: string, agentId: string | null) =>
      roomTriageState(
        await json<RoomAutoRouteJson>(`${roomPath(roomId)}/auto-route`, {
          method: 'PUT',
          body: { fallback_agent: agentId },
        })
      ),
    createRole: (roomId: string, input: RoomRoleInput) =>
      roles(`${roomPath(roomId)}/roles`, { method: 'POST', body: input }),
    updateRole: (
      roomId: string,
      name: string,
      changes: { instructions: string; exclusive: boolean }
    ) => roles(`${roomPath(roomId)}/roles/${segment(name)}`, { method: 'PATCH', body: changes }),
    deleteRole: (roomId: string, name: string) =>
      roles(`${roomPath(roomId)}/roles/${segment(name)}`, { method: 'DELETE' }),
    listGroups: async (): Promise<RoomGroup[]> =>
      (await json<RoomGroup[]>('/room-groups')).map((group) => ({
        id: group.id,
        name: group.name,
      })),
    listSchedules: async (roomId: string) =>
      (await json<ScheduleJson[]>(`${roomPath(roomId)}/schedules`)).map(schedule),
    createSchedule: async (roomId: string, draft: RoomScheduleDraft) =>
      schedule(
        await json<ScheduleJson>(`${roomPath(roomId)}/schedules`, {
          method: 'POST',
          body: scheduleBody(draft),
        })
      ),
    updateSchedule: async (roomId: string, scheduleId: string, draft: RoomScheduleDraft) =>
      schedule(
        await json<ScheduleJson>(schedulePath(roomId, scheduleId), {
          method: 'PUT',
          body: scheduleBody(draft),
        })
      ),
    setSchedulePaused: async (roomId: string, scheduleId: string, paused: boolean) =>
      schedule(
        await json<ScheduleJson>(`${schedulePath(roomId, scheduleId)}/paused`, {
          method: 'PUT',
          body: { paused },
        })
      ),
    deleteSchedule: async (roomId: string, scheduleId: string) => {
      await call(schedulePath(roomId, scheduleId), { method: 'DELETE' });
    },
    listResources: async (roomId: string, kind: RoomResourceKind) =>
      (await json<ResourceJson[]>(`${roomPath(roomId)}/${kind}`)).map((r) => resource(kind, r)),
    listLibrary: async (kind: RoomResourceKind) =>
      (await json<ResourceJson[]>(`/${kind}`))
        .map((r) => resource(kind, r))
        .filter((r) => !r.roomScoped),
    setResourceAttached: async (
      roomId: string,
      kind: RoomResourceKind,
      resourceId: string,
      attached: boolean
    ) => {
      await call(`${roomPath(roomId)}/${kind}/${segment(resourceId)}`, {
        method: attached ? 'POST' : 'DELETE',
      });
    },
    getDocument: async (roomId: string, documentId: string): Promise<RoomDocument> => {
      const doc = await json<RoomDocumentJson>(
        `${roomPath(roomId)}/documents/${segment(documentId)}`
      );
      return {
        id: doc.id,
        name: doc.name,
        description: doc.description,
        content: doc.content,
        instructions: doc.instructions,
        roomScoped: doc.scope === 'room',
        createdByAgentName: doc.created_by_agent_name ?? null,
        canRemove: doc.can_remove,
      };
    },
    listLinkedRooms: async (roomId: string): Promise<LinkedRoom[]> =>
      (await json<LinkedRoomJson[]>(`${roomPath(roomId)}/linked-rooms`)).map((link) => ({
        roomId: link.target_room_id,
        name: link.target_room_name,
        description: link.target_room_description,
        label: link.label,
      })),
    addLinkedRoom: async (roomId: string, targetRoomId: string, label: string) => {
      await call(`${roomPath(roomId)}/linked-rooms`, {
        method: 'POST',
        body: { target_room_id: targetRoomId, label },
      });
    },
    removeLinkedRoom: async (roomId: string, targetRoomId: string) => {
      await call(`${roomPath(roomId)}/linked-rooms/${segment(targetRoomId)}`, {
        method: 'DELETE',
      });
    },
    /** Deletes the room; `retireChannel` also retires its channel as far as the platform allows. */
    deleteRoom: async (roomId: string, retireChannel: boolean): Promise<RetireOutcome | null> =>
      (
        await json<{ channel: RetireOutcome | null }>(
          `${roomPath(roomId)}?retire_channel=${retireChannel}`,
          { method: 'DELETE' }
        )
      ).channel,
  };
}

export type RoomSettingsClient = ReturnType<typeof createRoomSettingsClient>;
