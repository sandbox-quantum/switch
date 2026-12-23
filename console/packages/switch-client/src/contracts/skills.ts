/** The workspace's skills, as the skill routes answer for them. */

export interface SkillAttachedAgent {
  id: string;
  name: string;
  display_name?: string | null;
  controller_supports_skills?: boolean | null;
}

/** Why the viewer's agents hold this copy of a skill that is no longer shared,
 * and whose skill it was. The owner's name is null once that account is gone. */
export interface SkillKept {
  /** The original owner, whose skill this was. */
  owner_id?: string | null;
  owner_name: string | null;
  owner_in_workspace: boolean;
  kept_at: string | null;
  reason: 'unshared' | 'deleted' | 'owner_left' | null;
}

export interface SkillSummary {
  id: string;
  slug: string;
  title: string;
  description: string;
  owner_id: string;
  owner_name?: string | null;
  owner_in_workspace?: boolean;
  /** "public" once its owner shared it with the workspace. */
  read_visibility?: 'private' | 'public';
  /** False for a skill someone else shares, and for a kept copy. */
  can_edit?: boolean;
  has_scripts?: boolean;
  /** The viewer's own agents that have it. */
  attached_agents_count: number;
  /** Other people's agents that have it, and how many people those are. Only
   * the owner is told; null for everyone else. */
  others_agents_count?: number | null;
  others_people_count?: number | null;
  /** Rooms it is on, whoever can see them. Only the owner is told; null for
   * everyone else, absent from a server without skills on rooms. */
  rooms_count?: number | null;
  kept?: SkillKept | null;
  /** Shown only because the viewer is a workspace admin and sharing is off:
   * view-only, to remove it. */
  hidden_by_sharing_off?: boolean;
  file_count: number;
  source_kind?: string | null;
  imported_at?: string | null;
  delivery_warning?: string | null;
  /** On an agent's skills list, for an agent a machine runs: whether the skill
   * reached the machine. Absent from older servers and other lists. */
  status?: SkillDeliveryStatus | null;
  /** Why it didn't, as the machine reported. */
  device_code?: SkillDeviceCode | null;
  created_at: string;
  updated_at: string;
}

/** Whether a skill reached the agent's machine. A newer server may send
 * values this list doesn't name: show nothing for those. */
export type SkillDeliveryStatus =
  | 'sent'
  | 'over_count'
  | 'device_needs_update'
  | 'device_previous_version'
  | 'device_problem'
  | (string & {});

export type SkillDeviceCode =
  | 'too_large'
  | 'unreadable'
  | 'fetch_failed'
  | 'write_failed'
  | 'check_failed'
  | 'launcher_outdated'
  | 'host_outdated'
  | (string & {});

export interface SkillDetail extends SkillSummary {
  content: string;
  files: Record<string, string>;
  attached_agents: SkillAttachedAgent[];
  /** The rooms it is on that the viewer can see; absent from a server
   * without skills on rooms. */
  rooms?: SkillRoom[];
  edited_since_import?: boolean;
}

/** A room a skill is on, as the skill's page lists it. */
export interface SkillRoom {
  id: string;
  name: string;
  /** The messaging app the room is on, by name; null for a room on none. */
  bridge: string | null;
  agents_count: number;
  /** Whether the viewer may take the skill off this room. */
  can_detach: boolean;
  /** Whether an agent in the room needs its device updated first. Never which. */
  needs_update: boolean;
}

/** A room the viewer may put a skill on, with what would stop it. */
export interface SkillRoomCandidate {
  id: string;
  name: string;
  bridge: string | null;
  already_attached: boolean;
  /** Another skill of its short name is on the room, of those the viewer can read. */
  has_same_slug: boolean;
  /** The room holds as many skills as it may. */
  at_skill_limit: boolean;
}

/**
 * Whether one of the viewer's own agents gets a room's skill, and if not,
 * why. Never sent for another person's agent: its `status` is null.
 */
export type RoomSkillStatus =
  | 'sent'
  | 'over_count'
  | 'own_skill_same_name'
  | 'room_skill_same_name'
  | 'owner_cannot_use'
  | 'skill_unavailable'
  | 'device_needs_update'
  | 'device_problem'
  | 'index_only';

export interface RoomSkillPerson {
  id: string;
  name: string | null;
}

export interface RoomSkillReach {
  agent_id: string;
  agent_name: string;
  display_name?: string | null;
  owner_id?: string | null;
  /** Null for an agent the viewer doesn't own: only its owner sees whether
   * it got the skill. */
  status: RoomSkillStatus | null;
  /** Its device needs an update before it gets room skills. Shown for any
   * agent. */
  device_needs_update: boolean;
}

/** A skill on a room, as the room's Resources list it. */
export interface RoomSkill {
  id: string;
  name: string;
  slug: string;
  title: string;
  description: string;
  owner: RoomSkillPerson;
  shared: boolean;
  /** Reaches only its owner's agents: private, or sharing is off. */
  only_owner_agents: boolean;
  has_scripts: boolean;
  attached_by: RoomSkillPerson | null;
  attached_at: string;
  can_detach: boolean;
  reach: RoomSkillReach[];
}

/** One skill an agent's room gives it, on the agent's page. */
export interface AgentRoomSkill {
  id: string;
  name: string;
  slug: string;
  title: string;
  description: string;
  owner: RoomSkillPerson;
  shared: boolean;
  only_owner_agents: boolean;
  has_scripts: boolean;
  status: RoomSkillStatus;
}

/** The skills one of the agent's rooms gives it, which it has only there. */
export interface AgentRoomSkills {
  room_id: string;
  room_name: string;
  bridge: string | null;
  skills: AgentRoomSkill[];
}

export interface SkillCreateInput {
  slug: string;
  title?: string;
  description: string;
  content: string;
  files?: Record<string, string>;
}

export interface SkillUpdateInput {
  slug?: string;
  title?: string;
  description?: string;
  content?: string;
  files?: Record<string, string>;
}

export interface SkillLimitsResponse {
  upload_max_bytes: number;
  max_skill_bytes: number;
  max_file_bytes: number;
  max_total_bytes: number;
  max_extra_files: number;
  max_skills_per_agent: number;
  /** Absent from a server without skills on rooms. */
  max_skills_per_room?: number;
  max_room_skills_per_agent?: number;
  max_skill_rooms_per_agent?: number;
}

export interface SkillImportSkippedFile {
  path: string;
  reason: string;
}

export interface SkillImportPreviewFile {
  path: string;
  size_bytes: number;
  runnable?: boolean;
}

export interface SkillReimportDiff {
  changed: number;
  added: number;
  removed: number;
}

export interface SkillImportConfirmation {
  requires_confirmation: true;
  preview_sha256: string;
  slug: string;
  suggested_slug: string;
  existing_skill_id?: string | null;
  title: string;
  description: string;
  source_kind: string;
  files: SkillImportPreviewFile[];
  total_size_bytes: number;
  skipped_files: SkillImportSkippedFile[];
}

export interface SkillReimportConfirmation {
  requires_confirmation: true;
  preview_sha256: string;
  skill_id: string;
  slug: string;
  title: string;
  source_kind: string;
  file_count: number;
  total_size_bytes: number;
  files: SkillImportPreviewFile[];
  diff: SkillReimportDiff;
  skipped_files: SkillImportSkippedFile[];
  renamed_from?: string | null;
  edited_since_import: boolean;
  description_preserved?: boolean;
  attached_agents: SkillAttachedAgent[];
}

export interface SkillReimportResult extends SkillDetail {
  diff: SkillReimportDiff;
  renamed_from?: string | null;
  skipped_files: SkillImportSkippedFile[];
}

export type WebSkillImportSource =
  | { kind: 'zip'; file: File }
  /** A lone skill `.md` file, uploaded as a one-file folder holding SKILL.md. */
  | { kind: 'md'; file: File }
  | {
      kind: 'folder';
      folderName: string;
      entries: { path: string; file: File }[];
      skippedFiles?: SkillImportSkippedFile[];
    };

export interface SkillSharingSetting {
  members_can_share_skills: boolean;
  /** For an admin asking with `impact`: the agents turning sharing off would
   * affect. Null otherwise. */
  agents_affected?: number | null;
}

export interface SkillRemovalPreview {
  title: string;
  agents_count: number;
  people_count: number;
  /** Rooms it is on, which it comes off too; absent from an older server. */
  rooms_count?: number;
}

export interface SkillRemovalResult {
  agents_count: number;
  people_count: number;
  /** False when its owner made it private a moment before. */
  source_deleted: boolean;
  /** Not removed, because its owner made it private just before: they still have it. */
  owner_kept?: boolean;
  /** Whose skill it was; null once that account is gone. */
  owner_name?: string | null;
}

export interface SkillRemovalNotice {
  id: string;
  skill_id: string;
  skill_title: string;
  skill_slug: string;
  was_owner: boolean;
  agents: { id: string; name: string }[];
  removed_at: string;
}
