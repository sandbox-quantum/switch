import type {
  LinkedRoom,
  RoomAgentSettings,
  RoomChanges,
  RoomDocumentContent,
  RoomGroup,
  RoomResource,
  RoomResourceKind,
  RoomRoleInput,
  RoomRoutingChange,
  RoomSchedule,
  RoomScheduleDraft,
  RoomSettingsRoom,
} from '@switch-console/switch-client/contracts/room-settings';
import type { RoomSkill } from '@switch-console/switch-client/contracts/skills';
import type { ComponentType } from 'react';
import type { RoomSkillChoice } from '../model/room-skills';
import type { SkillAttachVocabulary } from '../model/skill-attach-picker';

/** A room's skills, for a server that has skills on rooms. */
export type RoomSkillsHost = {
  list: () => Promise<RoomSkill[]>;
  attach: (skillId: string) => Promise<RoomSkill>;
  detach: (skillId: string) => Promise<void>;
  /** The skills the viewer may put on a room: their own and the workspace's shared ones. */
  library: () => Promise<RoomSkillChoice[]>;
  /** Opens a skill's own page. */
  openSkill: (skillId: string) => void;
  /** "machine" in Switch Console, "device" in the web dashboard. */
  vocabulary: SkillAttachVocabulary;
  /** The most skills a room may hold, as the server says; 16 where it doesn't. */
  maxSkillsPerRoom?: () => Promise<number>;
  /** A refusal in the server's words; the room host's `describe` where unset. */
  describe?: (cause: unknown, fallback: string) => string;
};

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
  /** Claims ownership of an ownerless room as a workspace admin. */
  claimOwnership?: () => Promise<RoomSettingsRoom>;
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
  /** The room's skills; absent where the app can't reach them. */
  roomSkills?: RoomSkillsHost;
};
