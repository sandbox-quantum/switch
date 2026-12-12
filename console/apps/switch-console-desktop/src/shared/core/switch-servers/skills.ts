/**
 * Library skills stored in Switch and attached to managed agents.
 * Skills are private to their owner and delivered to Switch sessions.
 */

export type LibrarySkillAttachedAgent = {
  id: string;
  name: string;
  displayName: string | null;
  controllerSupportsSkills?: boolean | null;
  usage30dCount?: number;
  lastUsedAt?: string | null;
  usageTracked?: boolean;
};

export type SkillTrustStatus = 'clean' | 'alerted' | 'errored';

export type LibrarySkillSummary = {
  id: string;
  slug: string;
  title: string;
  description: string;
  ownerId: string;
  ownerName: string | null;
  attachedAgentsCount: number;
  fileCount: number;
  sourceUrl: string | null;
  sourceKind: string | null;
  importedAt: string | null;
  trustStatus: SkillTrustStatus | null;
  trustNote: string | null;
  savedByAgentId?: string | null;
  savedByAgentName?: string | null;
  templateId?: string | null;
  templateUpdateAvailable?: boolean;
  usage30dCount?: number;
  lastUsedAt?: string | null;
  usageCountedSince?: string | null;
  usageTracked?: boolean | null;
  hasUntrackedAgents?: boolean;
  attachedAt?: string | null;
  createdAt: string;
  updatedAt: string;
};

export type LibrarySkillDetail = LibrarySkillSummary & {
  content: string;
  files: Record<string, string>;
  attachedAgents: LibrarySkillAttachedAgent[];
  editedSinceImport: boolean;
};

export type LibrarySkillInput = {
  slug: string;
  title?: string;
  description?: string;
  content: string;
  files?: Record<string, string>;
};

export type LibrarySkillChanges = Partial<LibrarySkillInput>;

export type WorkspaceSkillsSettings = {
  githubImportEnabled: boolean;
  workspaceGithubImportEnabled: boolean;
  orgGithubImportEnabled: boolean;
  serverFlagEnabled: boolean;
  disabledBy: 'server_flag' | 'organization' | 'workspace' | null;
};

export type SkippedImportFile = {
  path: string;
  reason: string;
};

export type SkillDiff = {
  changed: number;
  added: number;
  removed: number;
};

export type SkillImportInput =
  | {
      source: 'github';
      url: string;
      confirm?: boolean;
      previewSha256?: string;
    }
  | {
      source: 'folder';
      files: Record<string, string>;
      folderName?: string;
      confirm?: boolean;
      previewSha256?: string;
    }
  | {
      source: 'zip';
      zipPath: string;
      confirm?: boolean;
      previewSha256?: string;
    };

export type SkillReimportInput =
  | {
      source?: 'github';
      url?: string;
      confirm?: boolean;
      previewSha256?: string;
    }
  | {
      source: 'folder';
      files: Record<string, string>;
      folderName?: string;
      confirm?: boolean;
      previewSha256?: string;
    }
  | {
      source: 'zip';
      zipPath: string;
      confirm?: boolean;
      previewSha256?: string;
    };

export type PreviewImportFile = {
  path: string;
  sizeBytes: number;
};

export type SkillImportResult = {
  status: 'imported' | 'confirmation_required';
  slug: string;
  title: string;
  description: string;
  renamedFrom: string | null;
  existingSkillId: string | null;
  files: PreviewImportFile[];
  skippedFiles: SkippedImportFile[];
  fileCount: number;
  sourceUrl: string | null;
  sourceKind: string;
  previewSha256: string;
  skill: LibrarySkillDetail | null;
};

export type SkillReimportResult = {
  status: 'reimported' | 'confirmation_required';
  diff: SkillDiff;
  editedSinceImport: boolean;
  renamedFrom: string | null;
  files: PreviewImportFile[];
  skippedFiles: SkippedImportFile[];
  sourceUrl: string | null;
  sourceKind: string;
  previewSha256: string;
  skill: LibrarySkillDetail | null;
};

export type PickedSkillFolder = {
  folderName: string;
  files: Record<string, string>;
  skippedFiles: SkippedImportFile[];
  totalBytes: number;
};

export type PickedSkillZip = {
  zipPath: string;
  fileName: string;
  sizeBytes: number;
};

export type PickedCompanionFiles = {
  added: Record<string, string>;
  refused: SkippedImportFile[];
};
