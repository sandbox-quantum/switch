import fs from 'node:fs/promises';
import path from 'node:path';
import type {
  LibrarySkillChanges,
  LibrarySkillDetail,
  LibrarySkillInput,
  LibrarySkillSummary,
  SkillImportInput,
  SkillImportResult,
  SkillReimportInput,
  SkillReimportResult,
  SkillTrustStatus,
  WorkspaceSkillsSettings,
} from '@shared/core/switch-servers/skills';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { gatewayFetch } from './gateway-client';
import { readSkillZipSafe } from './skill-fs-picker';

type SkillSummaryJson = {
  id: string;
  slug: string;
  title: string;
  description: string;
  owner_id: string;
  owner_name?: string | null;
  attached_agents_count?: number;
  file_count?: number;
  source_url?: string | null;
  source_kind?: string | null;
  imported_at?: string | null;
  trust_status?: SkillTrustStatus | null;
  trust_note?: string | null;
  saved_by_agent_id?: string | null;
  saved_by_agent_name?: string | null;
  template_id?: string | null;
  template_update_available?: boolean;
  usage_30d_count?: number;
  last_used_at?: string | null;
  usage_counted_since?: string | null;
  usage_tracked?: boolean | null;
  has_untracked_agents?: boolean;
  attached_at?: string | null;
  created_at: string;
  updated_at: string;
};

type SkillDetailJson = SkillSummaryJson & {
  content: string;
  files?: Record<string, string>;
  attached_agents?: {
    id: string;
    name: string;
    display_name?: string | null;
    controller_supports_skills?: boolean | null;
    usage_30d_count?: number;
    last_used_at?: string | null;
    usage_tracked?: boolean;
  }[];
  edited_since_import?: boolean;
};

type WorkspaceSkillsSettingsJson = {
  github_import_enabled: boolean;
  workspace_github_import_enabled: boolean;
  org_github_import_enabled: boolean;
  server_flag_enabled: boolean;
  disabled_by: 'server_flag' | 'organization' | 'workspace' | null;
};

type SkillImportResponseJson = {
  status: 'imported' | 'confirmation_required';
  slug: string;
  title: string;
  description: string;
  renamed_from?: string | null;
  existing_skill_id?: string | null;
  files?: { path: string; size_bytes: number }[];
  skipped_files?: { path: string; reason: string }[];
  file_count?: number;
  source_url?: string | null;
  source_kind: string;
  preview_sha256: string;
  skill?: SkillDetailJson | null;
};

type SkillReimportResponseJson = {
  status: 'reimported' | 'confirmation_required';
  diff: { changed: number; added: number; removed: number };
  edited_since_import: boolean;
  renamed_from?: string | null;
  files?: { path: string; size_bytes: number }[];
  skipped_files?: { path: string; reason: string }[];
  source_url?: string | null;
  source_kind: string;
  preview_sha256: string;
  skill?: SkillDetailJson | null;
};

function mapSummary(r: SkillSummaryJson): LibrarySkillSummary {
  return {
    id: r.id,
    slug: r.slug,
    title: r.title,
    description: r.description,
    ownerId: r.owner_id,
    ownerName: r.owner_name ?? null,
    attachedAgentsCount: r.attached_agents_count ?? 0,
    fileCount: r.file_count ?? 1,
    sourceUrl: r.source_url ?? null,
    sourceKind: r.source_kind ?? null,
    importedAt: r.imported_at ?? null,
    trustStatus: r.trust_status ?? null,
    trustNote: r.trust_note ?? null,
    savedByAgentId: r.saved_by_agent_id ?? null,
    savedByAgentName: r.saved_by_agent_name ?? null,
    templateId: r.template_id ?? null,
    templateUpdateAvailable: r.template_update_available ?? false,
    usage30dCount: typeof r.usage_30d_count === 'number' ? r.usage_30d_count : undefined,
    lastUsedAt: r.last_used_at ?? null,
    usageCountedSince: r.usage_counted_since ?? null,
    usageTracked: typeof r.usage_tracked === 'boolean' ? r.usage_tracked : null,
    hasUntrackedAgents: r.has_untracked_agents === true,
    attachedAt: r.attached_at ?? null,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
  };
}

function mapDetail(r: SkillDetailJson): LibrarySkillDetail {
  return {
    ...mapSummary(r),
    content: r.content,
    files: r.files ?? {},
    attachedAgents: (r.attached_agents ?? []).map((a) => ({
      id: a.id,
      name: a.name,
      displayName: a.display_name ?? null,
      controllerSupportsSkills: a.controller_supports_skills ?? null,
      usage30dCount: typeof a.usage_30d_count === 'number' ? a.usage_30d_count : undefined,
      lastUsedAt: a.last_used_at ?? null,
      usageTracked: typeof a.usage_tracked === 'boolean' ? a.usage_tracked : undefined,
    })),
    editedSinceImport: r.edited_since_import ?? false,
  };
}

export async function fetchSkills(server: SwitchServer): Promise<LibrarySkillSummary[]> {
  const res = await gatewayFetch(server, '/skills', { authenticated: true });
  return ((await res.json()) as SkillSummaryJson[]).map(mapSummary);
}

export async function fetchSkill(
  server: SwitchServer,
  skillId: string
): Promise<LibrarySkillDetail> {
  const res = await gatewayFetch(server, `/skills/${encodeURIComponent(skillId)}`, {
    authenticated: true,
  });
  return mapDetail((await res.json()) as SkillDetailJson);
}

export async function createSkill(
  server: SwitchServer,
  input: LibrarySkillInput
): Promise<LibrarySkillDetail> {
  const res = await gatewayFetch(server, '/skills', {
    method: 'POST',
    authenticated: true,
    body: {
      slug: input.slug,
      ...(input.title !== undefined ? { title: input.title } : {}),
      ...(input.description !== undefined ? { description: input.description } : {}),
      content: input.content,
      ...(input.files !== undefined ? { files: input.files } : {}),
    },
  });
  return mapDetail((await res.json()) as SkillDetailJson);
}

export async function updateSkill(
  server: SwitchServer,
  skillId: string,
  changes: LibrarySkillChanges
): Promise<LibrarySkillDetail> {
  const res = await gatewayFetch(server, `/skills/${encodeURIComponent(skillId)}`, {
    method: 'PATCH',
    authenticated: true,
    body: {
      ...(changes.slug !== undefined ? { slug: changes.slug } : {}),
      ...(changes.title !== undefined ? { title: changes.title } : {}),
      ...(changes.description !== undefined ? { description: changes.description } : {}),
      ...(changes.content !== undefined ? { content: changes.content } : {}),
      ...(changes.files !== undefined ? { files: changes.files } : {}),
    },
  });
  return mapDetail((await res.json()) as SkillDetailJson);
}

export async function deleteSkill(server: SwitchServer, skillId: string): Promise<void> {
  await gatewayFetch(server, `/skills/${encodeURIComponent(skillId)}`, {
    method: 'DELETE',
    authenticated: true,
  });
}

export async function fetchWorkspaceSkillsSettings(
  server: SwitchServer
): Promise<WorkspaceSkillsSettings> {
  const res = await gatewayFetch(server, '/workspace/skills-settings', {
    authenticated: true,
  });
  const data = (await res.json()) as WorkspaceSkillsSettingsJson;
  return {
    githubImportEnabled: data.github_import_enabled,
    workspaceGithubImportEnabled: data.workspace_github_import_enabled,
    orgGithubImportEnabled: data.org_github_import_enabled,
    serverFlagEnabled: data.server_flag_enabled,
    disabledBy: data.disabled_by,
  };
}

async function buildZipFormData(
  zipPath: string,
  confirm: boolean,
  previewSha256?: string
): Promise<FormData> {
  const checked = await readSkillZipSafe(zipPath);
  const bytes = await fs.readFile(checked.zipPath);
  const form = new FormData();
  form.set('confirm', confirm ? 'true' : 'false');
  if (previewSha256) form.set('preview_sha256', previewSha256);
  form.set('file', new Blob([bytes], { type: 'application/zip' }), path.basename(checked.fileName));
  return form;
}

export async function importSkill(
  server: SwitchServer,
  input: SkillImportInput
): Promise<SkillImportResult> {
  let res: Response;
  if (input.source === 'zip') {
    const formData = await buildZipFormData(
      input.zipPath,
      Boolean(input.confirm),
      input.previewSha256
    );
    res = await gatewayFetch(server, '/skills/import', {
      method: 'POST',
      authenticated: true,
      formData,
      long: true,
    });
  } else if (input.source === 'folder') {
    res = await gatewayFetch(server, '/skills/import', {
      method: 'POST',
      authenticated: true,
      long: true,
      body: {
        source: 'folder',
        files: input.files,
        ...(input.folderName ? { folder_name: input.folderName } : {}),
        confirm: Boolean(input.confirm),
        ...(input.previewSha256 ? { preview_sha256: input.previewSha256 } : {}),
      },
    });
  } else {
    res = await gatewayFetch(server, '/skills/import', {
      method: 'POST',
      authenticated: true,
      long: true,
      body: {
        source: 'github',
        url: input.url,
        confirm: Boolean(input.confirm),
        ...(input.previewSha256 ? { preview_sha256: input.previewSha256 } : {}),
      },
    });
  }
  const data = (await res.json()) as SkillImportResponseJson;
  return {
    status: data.status,
    slug: data.slug,
    title: data.title,
    description: data.description,
    renamedFrom: data.renamed_from ?? null,
    existingSkillId: data.existing_skill_id ?? null,
    files: (data.files ?? []).map((f) => ({ path: f.path, sizeBytes: f.size_bytes })),
    skippedFiles: data.skipped_files ?? [],
    fileCount: data.file_count ?? 1,
    sourceUrl: data.source_url ?? null,
    sourceKind: data.source_kind,
    previewSha256: data.preview_sha256,
    skill: data.skill ? mapDetail(data.skill) : null,
  };
}

export async function reimportSkill(
  server: SwitchServer,
  skillId: string,
  input: SkillReimportInput
): Promise<SkillReimportResult> {
  const route = `/skills/${encodeURIComponent(skillId)}/reimport`;
  let res: Response;
  if (input.source === 'zip') {
    const formData = await buildZipFormData(
      input.zipPath,
      Boolean(input.confirm),
      input.previewSha256
    );
    res = await gatewayFetch(server, route, {
      method: 'POST',
      authenticated: true,
      formData,
      long: true,
    });
  } else if (input.source === 'folder') {
    res = await gatewayFetch(server, route, {
      method: 'POST',
      authenticated: true,
      long: true,
      body: {
        source: 'folder',
        files: input.files,
        ...(input.folderName ? { folder_name: input.folderName } : {}),
        confirm: Boolean(input.confirm),
        ...(input.previewSha256 ? { preview_sha256: input.previewSha256 } : {}),
      },
    });
  } else {
    res = await gatewayFetch(server, route, {
      method: 'POST',
      authenticated: true,
      long: true,
      body: {
        ...(input.source ? { source: input.source } : {}),
        ...(input.url ? { url: input.url } : {}),
        confirm: Boolean(input.confirm),
        ...(input.previewSha256 ? { preview_sha256: input.previewSha256 } : {}),
      },
    });
  }
  const data = (await res.json()) as SkillReimportResponseJson;
  return {
    status: data.status,
    diff: data.diff,
    editedSinceImport: data.edited_since_import,
    renamedFrom: data.renamed_from ?? null,
    files: (data.files ?? []).map((f) => ({ path: f.path, sizeBytes: f.size_bytes })),
    skippedFiles: data.skipped_files ?? [],
    sourceUrl: data.source_url ?? null,
    sourceKind: data.source_kind,
    previewSha256: data.preview_sha256,
    skill: data.skill ? mapDetail(data.skill) : null,
  };
}

export async function fetchAgentSkills(
  server: SwitchServer,
  agentId: string
): Promise<LibrarySkillSummary[]> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/skills`, {
    authenticated: true,
  });
  return ((await res.json()) as SkillSummaryJson[]).map(mapSummary);
}

export async function attachSkillToAgent(
  server: SwitchServer,
  agentId: string,
  skillId: string
): Promise<LibrarySkillSummary> {
  const res = await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/skills/${encodeURIComponent(skillId)}`,
    { method: 'POST', authenticated: true }
  );
  return mapSummary((await res.json()) as SkillSummaryJson);
}

export async function detachSkillFromAgent(
  server: SwitchServer,
  agentId: string,
  skillId: string
): Promise<void> {
  await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/skills/${encodeURIComponent(skillId)}`,
    { method: 'DELETE', authenticated: true }
  );
}
