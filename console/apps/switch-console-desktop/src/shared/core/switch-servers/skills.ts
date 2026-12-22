import type { SkillRoom } from '@switch-console/switch-client/contracts/skills';
/**
 * Library skills stored in Switch and attached to managed agents.
 */
import type { RoomSkillStatus } from '@switch-console/switch-client/contracts/skills';

export type { SkillLimits } from '@switch-console/chat-ui/model/skill-files';
export type { RoomSkillStatus };

export type LibraryRoomSkillPerson = {
  id: string;
  name: string | null;
};

/** One skill an agent's room gives it, on the agent's Skills tab. */
export type LibraryAgentRoomSkill = {
  id: string;
  name: string;
  slug: string;
  title: string;
  description: string;
  owner: LibraryRoomSkillPerson;
  shared: boolean;
  onlyOwnerAgents: boolean;
  hasScripts: boolean;
  status: RoomSkillStatus;
};

/** The skills one of the agent's active rooms gives it, only while in that room. */
export type LibraryAgentRoomSkills = {
  roomId: string;
  roomName: string;
  bridge: string | null;
  skills: LibraryAgentRoomSkill[];
};

export type LibrarySkillAttachedAgent = {
  id: string;
  name: string;
  displayName: string | null;
  controllerSupportsSkills?: boolean | null;
};

/** Which skills a list holds: the caller's own, or theirs plus everything shared. */
export type SkillScope = 'mine' | 'all';

/** Every list a server that can share answers: `hidden` is a workspace admin's, while sharing is off. */
export type SkillListScope = SkillScope | 'hidden';

/** Whether the workspace lets members share skills. */
export type SkillSharingSetting = {
  membersCanShareSkills: boolean;
};

/** What "Remove from workspace" would take away: counts only. */
export type SkillRemovalPreview = {
  title: string;
  agentsCount: number;
  peopleCount: number;
  /** Rooms it is on, which it comes off too; absent from an older server. */
  roomsCount?: number;
};

/** What "Remove from workspace" took away. `sourceDeleted` is false when its owner made it private first. */
export type SkillRemovalResult = {
  agentsCount: number;
  peopleCount: number;
  sourceDeleted: boolean;
  /** Not removed, because its owner made it private just before: they still have it. */
  ownerKept: boolean;
  /** Whose skill it was; null once that account is gone. */
  ownerName: string | null;
};

/** A skill a workspace admin removed that the caller owned or had on an agent. */
export type SkillRemovalNotice = {
  id: string;
  skillId: string;
  skillTitle: string;
  skillSlug: string;
  wasOwner: boolean;
  /** The caller's agents it came off. */
  agents: { id: string; name: string }[];
  removedAt: string;
};

/**
 * Why the caller holds a copy of a skill that is no longer shared, and whose
 * it was. Such a copy stays on the agents that had it and gets no updates.
 */
export type LibrarySkillKept = {
  ownerName: string | null;
  ownerInWorkspace: boolean;
  keptAt: string | null;
  reason: 'unshared' | 'deleted' | 'owner_left' | null;
};

export type LibrarySkillSummary = {
  id: string;
  slug: string;
  title: string;
  description: string;
  ownerId: string;
  ownerName: string | null;
  /** False once the owner has left the workspace. */
  ownerInWorkspace: boolean;
  /** `public` is shared with the workspace. Always `private` from a server that can't share. */
  readVisibility: 'private' | 'public';
  /** Whether the caller may change it: its owner, and never for a kept copy. */
  canEdit: boolean;
  hasScripts: boolean;
  /** How many of the caller's own agents have it. */
  attachedAgentsCount: number;
  /** Other people's agents that have it, and how many people: its owner only, else null. */
  othersAgentsCount: number | null;
  othersPeopleCount: number | null;
  /** Rooms it is on: its owner only, else null; absent from a server without skills on rooms. */
  roomsCount?: number | null;
  /** Set on a copy the caller kept after the skill stopped being shared. */
  kept: LibrarySkillKept | null;
  /** Shown only because the caller is a workspace admin and sharing is off: view-only, to remove it. */
  hiddenBySharingOff: boolean;
  fileCount: number;
  sourceKind: string | null;
  importedAt: string | null;
  deliveryWarning?: string | null;
  /** On an agent's skills list: whether the skill reached the agent's machine,
   * and why not (the server's `status` and `device_code`). Null from older
   * servers and other lists. */
  delivery?: {
    status: string | null;
    deviceCode: string | null;
  };
  createdAt: string;
  updatedAt: string;
};

export type LibrarySkillDetail = LibrarySkillSummary & {
  content: string;
  files: Record<string, string>;
  attachedAgents: LibrarySkillAttachedAgent[];
  editedSinceImport: boolean;
  /** The rooms it is on that the caller can see, as the server sends them;
   * absent from a server without skills on rooms. */
  rooms?: SkillRoom[];
};

export type LibrarySkillInput = {
  slug: string;
  title?: string;
  description?: string;
  content: string;
  files?: Record<string, string>;
};

export type LibrarySkillChanges = Partial<LibrarySkillInput>;

export type SkillImportSkippedFile = {
  path: string;
  reason: string;
};

export type SkillImportPreviewFile = {
  path: string;
  sizeBytes: number;
  runnable?: boolean;
};

export type SkillReimportDiff = {
  changed: number;
  added: number;
  removed: number;
};

export type SkillImportConfirmation = {
  requiresConfirmation: true;
  previewSha256: string;
  slug: string;
  suggestedSlug: string;
  existingSkillId: string | null;
  title: string;
  description: string;
  sourceKind: string;
  files: SkillImportPreviewFile[];
  totalSizeBytes: number;
  skippedFiles: SkillImportSkippedFile[];
};

export type SkillReimportConfirmation = {
  requiresConfirmation: true;
  previewSha256: string;
  skillId: string;
  slug: string;
  title: string;
  sourceKind: string;
  fileCount: number;
  totalSizeBytes: number;
  files: SkillImportPreviewFile[];
  diff: SkillReimportDiff;
  skippedFiles: SkillImportSkippedFile[];
  renamedFrom: string | null;
  editedSinceImport: boolean;
  descriptionPreserved: boolean;
  attachedAgents: LibrarySkillAttachedAgent[];
};

export type SkillReimportResult = LibrarySkillDetail & {
  diff: SkillReimportDiff;
  renamedFrom: string | null;
  skippedFiles: SkillImportSkippedFile[];
};

export type SkillImportSource =
  | { kind: 'zip'; filePath: string }
  /** A lone skill `.md` file, uploaded as a one-file folder holding SKILL.md. */
  | { kind: 'md'; filePath: string }
  /** A dropped `.md`, read in the renderer and sent as text, so the main
   * process never opens a dropped path (it may sit in a hidden folder). */
  | { kind: 'mdText'; fileName: string; text: string }
  | { kind: 'folder'; dirPath: string };

export type SkillImportOutcome =
  | { kind: 'confirmation'; confirmation: SkillImportConfirmation }
  | { kind: 'created'; skill: LibrarySkillDetail };

export type SkillReimportOutcome =
  | { kind: 'confirmation'; confirmation: SkillReimportConfirmation }
  | { kind: 'updated'; result: SkillReimportResult };
