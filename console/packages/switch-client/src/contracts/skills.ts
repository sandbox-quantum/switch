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
  /** A note about the agent's skills as a whole, the same on every entry. */
  device_note?: SkillDeviceNote | null;
  created_at: string;
  updated_at: string;
}

/** Whether a skill reached the agent's machine. A newer server may send
 * values this list doesn't name: show nothing for those. */
export type SkillDeliveryStatus =
  | 'sent'
  | 'over_count'
  | 'device_needs_update'
  | 'device_problem'
  | (string & {});

export type SkillDeviceCode =
  | 'too_large'
  | 'unreadable'
  | 'fetch_failed'
  | 'write_failed'
  | 'launcher_outdated'
  | 'host_outdated'
  | (string & {});

export type SkillDeviceNote =
  | 'config_too_large'
  | 'skills_retrying'
  | 'built_in_not_loaded'
  | 'controller_outdated'
  | (string & {});

export interface SkillDetail extends SkillSummary {
  content: string;
  files: Record<string, string>;
  attached_agents: SkillAttachedAgent[];
  edited_since_import?: boolean;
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
