/**
 * Library skills stored in Switch and attached to managed agents.
 */

export type LibrarySkillAttachedAgent = {
  id: string;
  name: string;
  displayName: string | null;
  controllerSupportsSkills?: boolean | null;
  agentUsage30dCount?: number | null;
  lastUsedAt?: string | null;
  usageTracked?: boolean;
};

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
  trustStatus: 'clean' | 'alerted' | 'errored' | null;
  trustNote: string | null;
  savedByAgentId: string | null;
  savedByAgentName: string | null;
  templateId: string | null;
  usage30dCount: number | null;
  lastUsedAt: string | null;
  hasTrackedAgents: boolean | null;
  agentUsage30dCount: number | null;
  agentLastUsedAt: string | null;
  usageTracked: boolean | null;
  attachedAt: string | null;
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
  organizationName: string | null;
};

export type SkillImportSkippedFile = {
  path: string;
  reason: string;
};

export type SkillImportPreviewFile = {
  path: string;
  sizeBytes: number;
};

export type SkillReimportDiff = {
  changed: number;
  added: number;
  removed: number;
};

export type SkillImportConfirmation = {
  requiresConfirmation: true;
  slug: string;
  suggestedSlug: string;
  existingSkillId: string | null;
  title: string;
  description: string;
  sourceUrl: string | null;
  sourceKind: string;
  files: SkillImportPreviewFile[];
  totalSizeBytes: number;
  skippedFiles: SkillImportSkippedFile[];
};

export type SkillReimportConfirmation = {
  requiresConfirmation: true;
  skillId: string;
  slug: string;
  title: string;
  sourceUrl: string | null;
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
  | { kind: 'github'; url: string }
  | { kind: 'zip'; filePath: string }
  | { kind: 'folder'; dirPath: string };

export type SkillImportOutcome =
  | { kind: 'confirmation'; confirmation: SkillImportConfirmation }
  | { kind: 'created'; skill: LibrarySkillDetail };

export type SkillReimportOutcome =
  | { kind: 'confirmation'; confirmation: SkillReimportConfirmation }
  | { kind: 'updated'; result: SkillReimportResult };

export type {
  TemplateAgentSkillPlan,
  TemplateSkillPlanRow,
  TemplateSkillPlanStatus,
} from '@switch-console/chat-ui/client/templates-client';
