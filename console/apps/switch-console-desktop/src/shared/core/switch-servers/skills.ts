/**
 * MVP Library skills stored in Switch and attached to managed agents.
 * Skills are private to their owner in the MVP and delivered only to Switch sessions.
 */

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
  createdAt: string;
  updatedAt: string;
};

export type LibrarySkillDetail = LibrarySkillSummary & {
  content: string;
  files: Record<string, string>;
  attachedAgents: LibrarySkillAttachedAgent[];
};

export type LibrarySkillInput = {
  slug: string;
  title?: string;
  description?: string;
  content: string;
};

export type LibrarySkillChanges = Partial<LibrarySkillInput>;
