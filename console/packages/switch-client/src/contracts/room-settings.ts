/** What an agent runs with in one room in place of its own settings, as the server gives it. */
export type RoomAgentSettings = {
  provider?: string | null;
  model?: string | null;
  advanced_config?: Record<string, unknown>;
  instructions?: string | null;
};

/** One selectable model an agent advertises, with optional provider and label. */
export type AgentModelOption = {
  name: string;
  description: string;
  provider?: string | null;
  display_name?: string | null;
};

/** One advanced setting a provider takes for a room, as the server describes it. */
export type RoomSettingField = {
  key: string;
  label: string;
  type: string;
  help?: string | null;
  placeholder?: string | null;
  /** A select's choices, the unset one (`""`) among them. */
  options?: { value: string; label: string }[] | null;
};

/** `public` lets every member of the workspace in; `private` only the owner (or the operator). */
export type RoomVisibility = 'public' | 'private';

/**
 * A room's access: who may see it. Changing a room is its owner's (or the
 * operator's) either way, so its write visibility is not read here.
 */
export type RoomAccess = 'public' | 'private';

export function roomAccessOf(read: RoomVisibility): RoomAccess {
  return read === 'private' ? 'private' : 'public';
}

/** What deleting a room does to its platform channel when asked to retire it (the gateway's `ChannelRetirement`). */
export type ChannelRetirement = 'archived' | 'deleted' | 'left' | 'kept';

/** What deleting a room did to its platform channel (the gateway's `RetireOutcome`). */
export type RetireOutcome = {
  outcome: ChannelRetirement | 'failed';
  reason: string | null;
};

/**
 * What someone may do with a room, as the server's room policy decides it.
 * `canManage` (owner or the operator): deleting it, changing who may see it,
 * naming it after its channel. `canWrite` (owner, room admin or the
 * operator): its name, description, instructions, roles and group.
 * `canArchive`, `canRemoveMembers` and `canUnlink` the same. `canAttach`,
 * `canInviteAgents` and `canAddPeople`: anyone in the room.
 */
export type RoomPermissions = {
  canWrite: boolean;
  canChangeMembers: boolean;
  canInviteAgents: boolean;
  canAddPeople: boolean;
  canAttach: boolean;
  canRemoveMembers: boolean;
  canManage: boolean;
  canArchive: boolean;
  canManageAdmins: boolean;
  canUnlink: boolean;
  /** Whether a workspace admin may claim ownership while the room has no owner. */
  canClaimOwnership?: boolean;
  /** Putting skills on the room or taking them off (owner or room admin).
   * Absent where the server has skills off or predates skills on rooms: the
   * room's skills aren't shown at all then. */
  canAttachSkills?: boolean;
};

/** A role an agent can take in a room, with who holds it by their server-side names. */
export type RoomRole = {
  name: string;
  instructions: string;
  /** Exclusive roles can be held by at most one agent at a time. */
  exclusive: boolean;
  heldBy: string[];
};

/** A role's own fields, as a room defines it. The name is fixed once made. */
export type RoomRoleInput = { name: string; instructions: string; exclusive: boolean };

/**
 * How a message that tags no agent reaches one in a room: Auto-route (the
 * decision model picks an agent, or nobody), Follow-ups (the agent a person
 * was just talking with), Mentions only (nobody) or One agent (a named agent).
 */
export type RoutingMode = 'auto_route' | 'follow_ups' | 'mentions_only' | 'one_agent';

/** The modes a workspace may make its default: every mode but One agent, which names a room's own agent. */
export type DefaultRoutingMode = Exclude<RoutingMode, 'one_agent'>;

/**
 * Where a room's mode comes from: its own choice, the workspace's default,
 * or the server's default when the workspace has not chosen one.
 */
export type RoutingSource = 'own' | 'workspace_default' | 'server_default';

/** An agent a routing setting names. */
export type RoutingAgent = { id: string; name: string };

/**
 * A room's routing (the gateway's room `routing`): the mode that applies,
 * where it comes from, the agent One agent names, and the triage agent that
 * gets the messages Auto-route can't decide while it is failing.
 * `autoRouteAvailable` and `autoRouteReason` say whether Auto-route can act
 * here (a workspace with no decision service can't), in the server's words.
 */
export type RoomRouting = {
  mode: RoutingMode;
  agent: RoutingAgent | null;
  source: RoutingSource;
  fallbackAgent: RoutingAgent | null;
  autoRouteAvailable: boolean;
  autoRouteReason: string | null;
};

/** What a routing write answers with: the room's routing less whether Auto-route can act, which a mode does not change. */
export type RoomRoutingState = Pick<RoomRouting, 'mode' | 'agent' | 'source' | 'fallbackAgent'>;

/** What naming the triage agent answers with: the agent, and whether Auto-route can act. */
export type RoomTriageState = Pick<
  RoomRouting,
  'fallbackAgent' | 'autoRouteAvailable' | 'autoRouteReason'
>;

/**
 * A change to a room's routing (`PUT /rooms/{id}/routing`): a mode, or
 * `default` to follow the workspace's default again. One agent names its
 * agent by name.
 */
export type RoomRoutingChange = { mode: RoutingMode | 'default'; agent: string | null };

/** One room as its settings show it (the gateway's `RoomDetail`). */
export type RoomSettingsRoom = {
  id: string;
  name: string;
  description: string;
  instructions: string | null;
  agentIds: string[];
  /** What each agent runs with in this room in place of its own settings, by
   * agent id. Undefined from a server that predates the field. */
  agentRoomSettings?: Record<string, RoomAgentSettings>;
  /** The agents whose settings for this room the viewer may change. */
  agentSettingsEditable?: string[];
  /** For each of those agents, the advanced settings its provider takes for a room. */
  agentSettingsFields?: Record<string, RoomSettingField[]>;
  /** For each direct agent in the room that advertises selectable models, its catalog. */
  agentSettingsModels?: Record<string, AgentModelOption[]>;
  bridgeId: string | null;
  bridgeType: string | null;
  bridgeDisplayName: string | null;
  isConsoleChat: boolean;
  archived: boolean;
  /** A workspace admin froze it: read-only, as archived. Undefined from an older server. */
  frozen?: boolean;
  createdAt: string;
  ownerName: string | null;
  viewerIsRoomAdmin: boolean;
  readVisibility: RoomVisibility;
  groupId: string | null;
  groupName: string | null;
  linkedChannelName: string | null;
  externalChannelId: string | null;
  transportRoomId: string | null;
  /** Undefined from a server that predates the field. */
  channelOnDelete?: ChannelRetirement | null;
  roles: RoomRole[];
  /** Undefined from a server that predates one routing mode per room. */
  routing?: RoomRouting;
};

/** A room as the gateway answers for it, with what the signed-in person may do there. */
export type RoomSettingsDetail = RoomSettingsRoom & { permissions: RoomPermissions };

/** A room's changeable fields; anything left out is left alone. */
export type RoomChanges = {
  name?: string;
  description?: string;
  instructions?: string;
  readVisibility?: RoomVisibility;
};

/** A message Switch posts to some of a room's agents on a timer (the gateway's `RoomScheduleDetail`). */
export type RoomSchedule = {
  id: string;
  authorId: string;
  /** The agent that set it up through its Switch tools; null for a person. */
  authorAgentId: string | null;
  agentIds: string[];
  text: string;
  /** A five-field cron rule read in `timezone`; null for a one-off. */
  cron: string | null;
  /** The one-off's moment, ISO 8601; null for a recurring schedule. */
  runAt: string | null;
  timezone: string;
  paused: boolean;
  /** Null once a one-off has been sent. */
  nextRunAt: string | null;
  lastRunAt: string | null;
};

/** What a schedule says, to whom and when. Exactly one of `cron` and `runAt`. */
export type RoomScheduleDraft = {
  agentIds: string[];
  text: string;
  cron: string | null;
  runAt: string | null;
  timezone: string;
};

export type RoomResourceKind = 'references' | 'documents' | 'packages';

/** A library item as a room lists it, or as the library offers it for attaching. */
export type RoomResource = {
  id: string;
  kind: RoomResourceKind;
  name: string;
  description: string;
  /** A reference's type as people read it ("GitHub"); null for anything else. */
  typeLabel: string | null;
  /** A reference's links; empty for anything else. */
  urls: string[];
  /** A document written in the room by one of its agents, rather than one from the library. */
  roomScoped: boolean;
  createdByAgentName: string | null;
  /** The packages this came in with, by id. */
  packageIds: string[];
  /** Whether the viewer may delete this room-scoped document, when the server says. */
  canRemove?: boolean;
  /** A document's content, when the listing carried it. */
  content?: string;
  ownerId: string | null;
  readVisibility: 'public' | 'private';
  /** Whether the viewer may open it, when the server says. */
  canRead?: boolean;
};

/** A document read in full, through the room it is attached to. */
export type RoomDocumentContent = {
  id: string;
  name: string;
  description: string;
  content: string;
};

/** A document as its room shows it on a page of its own: its content, and who made it and may remove it. */
export type RoomDocument = RoomDocumentContent & {
  instructions: string;
  /** Written in the room by one of its agents, so removing it deletes it; otherwise it is only unlinked. */
  roomScoped: boolean;
  createdByAgentName: string | null;
  /**
   * Whether the viewer may remove it: delete a room-scoped one (its creator,
   * the room's owner, a room admin or the operator), or unlink an attached
   * one (anyone taking part in the room, a room admin or the operator).
   */
  canRemove: boolean;
};

/** Another room this room points at, and why. */
export type LinkedRoom = { roomId: string; name: string; description: string; label: string };

export type RoomGroup = { id: string; name: string };
