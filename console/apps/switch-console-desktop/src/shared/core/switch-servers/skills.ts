/**
 * Library skills stored in Switch and attached to managed agents.
 */

export type { SkillLimits } from '@switch-console/chat-ui/model/skill-files';

export type LibrarySkillAttachedAgent = {
  id: string;
  name: string;
  displayName: string | null;
  controllerSupportsSkills?: boolean | null;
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
  sourceKind: string | null;
  importedAt: string | null;
  deliveryWarning?: string | null;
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
