import { readFile, stat } from 'node:fs/promises';
import path from 'node:path';
import { MAX_ZIP_UPLOAD_BYTES } from '@switch-console/chat-ui/model/skill-files';
import type {
  LibrarySkillChanges,
  LibrarySkillDetail,
  LibrarySkillInput,
  LibrarySkillSummary,
  SkillImportConfirmation,
  SkillImportOutcome,
  SkillImportSource,
  SkillReimportConfirmation,
  SkillReimportOutcome,
  SkillReimportResult,
  WorkspaceSkillsSettings,
} from '@shared/core/switch-servers/skills';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { gatewayFetch } from './gateway-client';
import { readSkillFolderSafe } from './skill-folder-reader';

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
  trust_status?: 'clean' | 'alerted' | 'errored' | null;
  trust_note?: string | null;
  saved_by_agent_id?: string | null;
  saved_by_agent_name?: string | null;
  template_id?: string | null;
  usage_30d_count?: number | null;
  last_used_at?: string | null;
  has_tracked_agents?: boolean | null;
  agent_usage_30d_count?: number | null;
  agent_last_used_at?: string | null;
  usage_tracked?: boolean | null;
  attached_at?: string | null;
  created_at: string;
  updated_at: string;
};

type SkillDetailJson = SkillSummaryJson & {
  content: string;
  files?: Record<string, string>;
  edited_since_import?: boolean;
  attached_agents?: {
    id: string;
    name: string;
    display_name?: string | null;
    controller_supports_skills?: boolean | null;
    agent_usage_30d_count?: number | null;
    last_used_at?: string | null;
    usage_tracked?: boolean;
  }[];
};

type WorkspaceSkillsSettingsJson = {
  github_import_enabled: boolean;
  workspace_github_import_enabled: boolean;
  org_github_import_enabled: boolean;
  server_flag_enabled: boolean;
  organization_name?: string | null;
};

type ImportConfirmationJson = {
  requires_confirmation: true;
  slug: string;
  suggested_slug: string;
  existing_skill_id?: string | null;
  title: string;
  description: string;
  source_url?: string | null;
  source_kind: string;
  files: { path: string; size_bytes: number }[];
  total_size_bytes: number;
  skipped_files?: { path: string; reason: string }[];
};

type ReimportConfirmationJson = {
  requires_confirmation: true;
  skill_id: string;
  slug: string;
  title: string;
  source_url?: string | null;
  source_kind: string;
  file_count: number;
  total_size_bytes: number;
  files: { path: string; size_bytes: number }[];
  diff: { changed: number; added: number; removed: number };
  skipped_files?: { path: string; reason: string }[];
  renamed_from?: string | null;
  edited_since_import?: boolean;
  description_preserved?: boolean;
  attached_agents?: {
    id: string;
    name: string;
    display_name?: string | null;
    controller_supports_skills?: boolean | null;
  }[];
};

type ReimportResultJson = SkillDetailJson & {
  diff: { changed: number; added: number; removed: number };
  renamed_from?: string | null;
  skipped_files?: { path: string; reason: string }[];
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
    usage30dCount: typeof r.usage_30d_count === 'number' ? r.usage_30d_count : null,
    lastUsedAt: r.last_used_at ?? null,
    hasTrackedAgents: typeof r.has_tracked_agents === 'boolean' ? r.has_tracked_agents : null,
    agentUsage30dCount:
      typeof r.agent_usage_30d_count === 'number' ? r.agent_usage_30d_count : null,
    agentLastUsedAt: r.agent_last_used_at ?? null,
    usageTracked: typeof r.usage_tracked === 'boolean' ? r.usage_tracked : null,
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
    editedSinceImport: r.edited_since_import === true,
    attachedAgents: (r.attached_agents ?? []).map((a) => ({
      id: a.id,
      name: a.name,
      displayName: a.display_name ?? null,
      controllerSupportsSkills: a.controller_supports_skills ?? null,
      agentUsage30dCount:
        typeof a.agent_usage_30d_count === 'number' ? a.agent_usage_30d_count : null,
      lastUsedAt: a.last_used_at ?? null,
      usageTracked: a.usage_tracked !== false,
    })),
  };
}

function mapImportConfirmation(r: ImportConfirmationJson): SkillImportConfirmation {
  return {
    requiresConfirmation: true,
    slug: r.slug,
    suggestedSlug: r.suggested_slug,
    existingSkillId: r.existing_skill_id ?? null,
    title: r.title,
    description: r.description,
    sourceUrl: r.source_url ?? null,
    sourceKind: r.source_kind,
    files: r.files.map((f) => ({ path: f.path, sizeBytes: f.size_bytes })),
    totalSizeBytes: r.total_size_bytes,
    skippedFiles: r.skipped_files ?? [],
  };
}

function mapReimportConfirmation(r: ReimportConfirmationJson): SkillReimportConfirmation {
  return {
    requiresConfirmation: true,
    skillId: r.skill_id,
    slug: r.slug,
    title: r.title,
    sourceUrl: r.source_url ?? null,
    sourceKind: r.source_kind,
    fileCount: r.file_count,
    totalSizeBytes: r.total_size_bytes,
    files: r.files.map((f) => ({ path: f.path, sizeBytes: f.size_bytes })),
    diff: r.diff,
    skippedFiles: r.skipped_files ?? [],
    renamedFrom: r.renamed_from ?? null,
    editedSinceImport: r.edited_since_import === true,
    descriptionPreserved: r.description_preserved === true,
    attachedAgents: (r.attached_agents ?? []).map((a) => ({
      id: a.id,
      name: a.name,
      displayName: a.display_name ?? null,
      controllerSupportsSkills: a.controller_supports_skills ?? null,
    })),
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

export async function fetchWorkspaceSkillsSettings(
  server: SwitchServer
): Promise<WorkspaceSkillsSettings> {
  const res = await gatewayFetch(server, '/skills/settings', { authenticated: true });
  const r = (await res.json()) as WorkspaceSkillsSettingsJson;
  return {
    githubImportEnabled: r.github_import_enabled,
    workspaceGithubImportEnabled: r.workspace_github_import_enabled,
    orgGithubImportEnabled: r.org_github_import_enabled,
    serverFlagEnabled: r.server_flag_enabled,
    organizationName: r.organization_name ?? null,
  };
}

export async function createSkill(
  server: SwitchServer,
  input: LibrarySkillInput
): Promise<LibrarySkillDetail> {
  const res = await gatewayFetch(server, '/skills', {
    method: 'POST',
    authenticated: true,
    long: true,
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
    long: true,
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

async function buildImportFormData(
  source: Exclude<SkillImportSource, { kind: 'github' }>,
  fields: Record<string, string>
): Promise<FormData> {
  const form = new FormData();
  for (const [k, v] of Object.entries(fields)) {
    form.append(k, v);
  }
  if (source.kind === 'zip') {
    const st = await stat(source.filePath);
    if (st.size > MAX_ZIP_UPLOAD_BYTES) {
      throw new Error('That zip is too big to upload (more than 25 MB, or more than 5,000 files).');
    }
    const raw = await readFile(source.filePath);
    const filename = path.basename(source.filePath);
    form.append('file', new Blob([new Uint8Array(raw)], { type: 'application/zip' }), filename);
    return form;
  }

  const folder = await readSkillFolderSafe(source.dirPath);
  form.append('folder_name', folder.folderName);
  if (folder.skippedFiles.length > 0) {
    form.append('locally_skipped', JSON.stringify(folder.skippedFiles));
  }
  for (const entry of folder.entries) {
    form.append('paths', entry.relativePath);
    form.append(
      'files',
      new Blob([new Uint8Array(entry.data)], { type: 'text/plain' }),
      path.basename(entry.relativePath)
    );
  }
  return form;
}

export async function importSkill(
  server: SwitchServer,
  params: {
    source: SkillImportSource;
    preview?: boolean;
    confirmSkipped?: boolean;
  }
): Promise<SkillImportOutcome> {
  let res: Response;
  if (params.source.kind === 'github') {
    res = await gatewayFetch(server, '/skills/import', {
      method: 'POST',
      authenticated: true,
      long: true,
      body: {
        url: params.source.url,
        preview: params.preview === true,
        confirm_skipped: params.confirmSkipped === true,
      },
    });
  } else {
    const form = await buildImportFormData(params.source, {
      ...(params.preview ? { preview: 'true' } : {}),
      ...(params.confirmSkipped ? { confirm_skipped: 'true' } : {}),
    });
    res = await gatewayFetch(server, '/skills/import', {
      method: 'POST',
      authenticated: true,
      long: true,
      formData: form,
    });
  }
  const data = (await res.json()) as ImportConfirmationJson | SkillDetailJson;
  if ('requires_confirmation' in data && data.requires_confirmation) {
    return { kind: 'confirmation', confirmation: mapImportConfirmation(data) };
  }
  return { kind: 'created', skill: mapDetail(data as SkillDetailJson) };
}

export async function reimportSkill(
  server: SwitchServer,
  skillId: string,
  params: {
    source: SkillImportSource;
    confirm?: boolean;
  }
): Promise<SkillReimportOutcome> {
  const endpoint = `/skills/${encodeURIComponent(skillId)}/reimport`;
  let res: Response;
  if (params.source.kind === 'github') {
    res = await gatewayFetch(server, endpoint, {
      method: 'POST',
      authenticated: true,
      long: true,
      body: {
        url: params.source.url,
        confirm: params.confirm === true,
      },
    });
  } else {
    const form = await buildImportFormData(params.source, {
      confirm: params.confirm ? 'true' : 'false',
    });
    res = await gatewayFetch(server, endpoint, {
      method: 'POST',
      authenticated: true,
      long: true,
      formData: form,
    });
  }
  const data = (await res.json()) as ReimportConfirmationJson | ReimportResultJson;
  if ('requires_confirmation' in data && data.requires_confirmation) {
    return { kind: 'confirmation', confirmation: mapReimportConfirmation(data) };
  }
  const resultJson = data as ReimportResultJson;
  const result: SkillReimportResult = {
    ...mapDetail(resultJson),
    diff: resultJson.diff,
    renamedFrom: resultJson.renamed_from ?? null,
    skippedFiles: resultJson.skipped_files ?? [],
  };
  return { kind: 'updated', result };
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
