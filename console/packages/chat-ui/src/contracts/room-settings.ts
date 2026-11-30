import type { ComponentType } from 'react';

/** `public` lets every member of the workspace in; `private` only the owner and admins. */
export type RoomVisibility = 'public' | 'private';

/**
 * A room's access: who may see it. Changing a room is its owner's and the
 * admins' either way, so its write visibility is not read here.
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
 * `canManage` (owner or workspace admin): deleting it, changing who may see
 * it, naming it after its channel. `canWrite` (owner, room admin or
 * workspace admin): its name, description, instructions, roles and group.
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
 * A room's auto-route setting (`!auto-route`) and whether it can take effect:
 * `available` is false when the feature is off or the workspace has no
 * decision backend, and `reason` then says what is missing.
 */
export type RoomAutoRoute = {
  on: boolean;
  available: boolean;
  reason: string | null;
  fallbackAgent: string | null;
  fallbackAgentName: string | null;
  /** The room's assigned agent (`!assign-agent`), which gets every message first. */
  assignedAgent: string | null;
  assignedAgentName: string | null;
};

/** One room as its settings show it (the gateway's `RoomDetail`). */
export type RoomSettingsRoom = {
  id: string;
  name: string;
  description: string;
  instructions: string | null;
  agentIds: string[];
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
  /** Undefined from a server that predates decision routing. */
  autoRoute?: RoomAutoRoute;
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
  setGroup: (groupId: string | null) => Promise<RoomSettingsRoom>;
  setArchived: (archived: boolean) => Promise<RoomSettingsRoom>;
  setAutoRoute: (changes: { on?: boolean; fallbackAgent?: string | null }) => Promise<void>;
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
