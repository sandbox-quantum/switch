import type { ComponentType } from 'react';
import type { RoomAgentSettings, RoomSettingField } from '../model/room-agent-settings';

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
  bridgeId: string | null;
  bridgeType: string | null;
  bridgeDisplayName: string | null;
  isConsoleChat: boolean;
  archived: boolean;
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

/** Another room this room points at, and why. */
export type LinkedRoom = { roomId: string; name: string; description: string; label: string };

export type RoomGroup = { id: string; name: string };

/**
 * How a room's settings and resources reach Switch and the app around them,
 * for one room. Each write resolves once the app has stored the answer where
 * it reads the room, so every view of the room shows what the server holds.
 * A refusal rejects, in the server's words.
 */
export type RoomSettingsHost = {
  /** Scopes the room's reads in the query cache: its workspace. */
  scope: string;
  /** A failure in words, or `fallback` when it says nothing better. */
  describe: (cause: unknown, fallback: string) => string;
  updateRoom: (changes: RoomChanges) => Promise<RoomSettingsRoom>;
  /** Names the room after its linked channel. */
  syncRoomName: () => Promise<RoomSettingsRoom>;
  /** Replaces what an agent runs with in this room; empty settings clear them. */
  setAgentRoomSettings: (agentId: string, settings: RoomAgentSettings) => Promise<RoomSettingsRoom>;
  setGroup: (groupId: string | null) => Promise<RoomSettingsRoom>;
  setArchived: (archived: boolean) => Promise<RoomSettingsRoom>;
  setRouting: (change: RoomRoutingChange) => Promise<void>;
  /** Names the room's triage agent for Auto-route, or nobody. */
  setTriageAgent: (agentId: string | null) => Promise<void>;
  createRole: (role: RoomRoleInput) => Promise<void>;
  updateRole: (
    name: string,
    changes: { instructions: string; exclusive: boolean }
  ) => Promise<void>;
  deleteRole: (name: string) => Promise<void>;
  listGroups: () => Promise<RoomGroup[]>;
  listSchedules: () => Promise<RoomSchedule[]>;
  createSchedule: (draft: RoomScheduleDraft) => Promise<unknown>;
  updateSchedule: (scheduleId: string, draft: RoomScheduleDraft) => Promise<unknown>;
  setSchedulePaused: (scheduleId: string, paused: boolean) => Promise<unknown>;
  deleteSchedule: (scheduleId: string) => Promise<void>;
  listResources: (kind: RoomResourceKind) => Promise<RoomResource[]>;
  /** The library's items of one kind the viewer may read, for attaching. */
  listLibrary: (kind: RoomResourceKind) => Promise<RoomResource[]>;
  setResourceAttached: (
    kind: RoomResourceKind,
    resourceId: string,
    attached: boolean
  ) => Promise<void>;
  getDocument: (documentId: string) => Promise<RoomDocumentContent>;
  listLinkedRooms: () => Promise<LinkedRoom[]>;
  addLinkedRoom: (targetRoomId: string, label: string) => Promise<unknown>;
  removeLinkedRoom: (targetRoomId: string) => Promise<void>;
  /** The rooms the viewer can read in the room's workspace, for linking. */
  linkableRooms: () => { id: string; name: string; archived: boolean }[];
  openRoom: (roomId: string) => void;
  openLink: (url: string) => void;
  /** Opens an item's own page in Resources; null where there is none to open. */
  openLibraryItem: ((kind: RoomResourceKind, itemId: string) => void) | null;
  /** Asks to delete the room, in the app's own confirmation. */
  requestDelete: (room: RoomSettingsRoom) => void;
  /** A messaging app's name as people read it. */
  platformLabel: (bridgeType: string) => string;
  /** Renders a document's markdown. */
  Markdown: ComponentType<{ content: string }>;
};
