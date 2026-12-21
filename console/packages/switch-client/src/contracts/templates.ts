/** The workspace's saved templates, as the template routes answer for them. */

/** What a template is for, from the server's fixed list. */
export type TemplateUseCase =
  | 'engineering'
  | 'product'
  | 'support'
  | 'research'
  | 'ops'
  | 'personal'
  | 'sales'
  | 'marketing';

export interface TemplateSummary {
  id: string;
  /** Null for a template that comes with Switch. */
  owner_id: string | null;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  /** Comes with Switch: on every workspace, and changed by nobody. */
  official: boolean;
  name: string;
  description: string;
  kind: string;
  /** Null when nobody said. */
  use_case: TemplateUseCase | null;
  /** How many agents and rooms its document describes, conditional ones
   * included; null for a document the server could not read. */
  agent_count: number | null;
  room_count: number | null;
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  /** What the signed-in user may do with it, as the server judges it. */
  can_edit: boolean;
  can_manage: boolean;
  /** Why a person should not run it by hand (switch-buddy, which Switch
   * Console sets up itself); null when nothing stands in the way. */
  run_blocked_reason: string | null;
  /** How many times it has been run in this workspace, since runs were
   * first counted, and when last (ISO 8601); null if never. */
  run_count: number;
  last_run_at: string | null;
  version: number;
  size_bytes: number;
  created_at: string;
  updated_at: string;
}

export interface TemplateDetail extends TemplateSummary {
  content: string;
}

export interface TemplateCreateInput {
  name: string;
  description: string;
  kind: string;
  content: string;
  use_case: TemplateUseCase | null;
  read_visibility?: 'public' | 'private';
  write_visibility?: 'public' | 'private';
}

export interface TemplateUpdateInput {
  name?: string;
  description?: string;
  kind?: string;
  content?: string;
  /** Null clears it; left out, it stays as it is. */
  use_case?: TemplateUseCase | null;
  read_visibility?: 'public' | 'private';
  write_visibility?: 'public' | 'private';
}

export interface TemplateDeleteResult {
  deleted_id: string;
}

export interface TemplateFilter {
  /** Matched by the server against name and description. */
  q?: string;
  kind?: string;
  owner_id?: string;
}

export interface TemplateFinding {
  code: string;
  message: string;
  subject: string | null;
  blocking: boolean;
}

export interface TemplateValidation {
  ok: boolean;
  /** The server refuses an upload of this document. */
  blocked: boolean;
  errors: TemplateFinding[];
  warnings: TemplateFinding[];
}
