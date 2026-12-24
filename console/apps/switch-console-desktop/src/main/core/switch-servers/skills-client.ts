import path from 'node:path';
import { ROOM_SKILL_LIMIT } from '@switch-console/chat-ui/model/room-skills';
import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  type SkillLimits,
  skillFileTooBigMessage,
} from '@switch-console/chat-ui/model/skill-files';
import {
  isFallbackSkillName,
  SKILL_HEADER_MISSING_MESSAGE,
  skillHeaderProblem,
} from '@switch-console/chat-ui/model/skill-frontmatter';
import type {
  AgentRoomSkills as AgentRoomSkillsJson,
  RoomSkill,
  SkillRoom,
  SkillRoomCandidate,
} from '@switch-console/switch-client/contracts/skills';
import type {
  LibraryAgentRoomSkills,
  LibrarySkillChanges,
  LibrarySkillDetail,
  LibrarySkillInput,
  LibrarySkillKept,
  LibrarySkillSummary,
  SkillImportConfirmation,
  SkillImportOutcome,
  SkillImportSource,
  SkillReimportConfirmation,
  SkillReimportOutcome,
  SkillReimportResult,
  SkillListScope,
  SkillRemovalNotice,
  SkillRemovalPreview,
  SkillRemovalResult,
  SkillSharingSetting,
} from '@shared/core/switch-servers/skills';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { gatewayFetch } from './gateway-client';
import {
  readRegularFileNoFollow,
  readSkillFolderSafe,
  SkillFileTooLargeError,
} from './skill-folder-reader';
import { confineUserSkillPath } from './skill-fs-picker';

type SkillSummaryJson = {
  id: string;
  slug: string;
  title: string;
  description: string;
  owner_id: string;
  owner_name?: string | null;
  owner_in_workspace?: boolean;
  read_visibility?: string;
  can_edit?: boolean;
  has_scripts?: boolean;
  attached_agents_count?: number;
  others_agents_count?: number | null;
  others_people_count?: number | null;
  rooms_count?: number | null;
  kept?: {
    owner_name?: string | null;
    owner_in_workspace?: boolean;
    kept_at?: string | null;
    reason?: string | null;
  } | null;
  hidden_by_sharing_off?: boolean;
  file_count?: number;
  source_kind?: string | null;
  imported_at?: string | null;
  delivery_warning?: string | null;
  status?: string | null;
  device_code?: string | null;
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
  }[];
  rooms?: SkillRoom[];
};

type SkillLimitsJson = {
  upload_max_bytes: number;
  max_skill_bytes: number;
  max_file_bytes: number;
  max_total_bytes: number;
  max_extra_files: number;
  max_skills_per_agent: number;
  max_skills_per_room?: number;
};

type ImportConfirmationJson = {
  requires_confirmation: true;
  preview_sha256: string;
  slug: string;
  suggested_slug: string;
  existing_skill_id?: string | null;
  title: string;
  description: string;
  source_kind: string;
  files: { path: string; size_bytes: number; runnable?: boolean }[];
  total_size_bytes: number;
  skipped_files?: { path: string; reason: string }[];
};

type ReimportConfirmationJson = {
  requires_confirmation: true;
  preview_sha256: string;
  skill_id: string;
  slug: string;
  title: string;
  source_kind: string;
  file_count: number;
  total_size_bytes: number;
  files: { path: string; size_bytes: number; runnable?: boolean }[];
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

const KEPT_REASONS = ['unshared', 'deleted', 'owner_left'] as const;

function mapKept(kept: SkillSummaryJson['kept']): LibrarySkillKept | null {
  if (!kept) return null;
  return {
    ownerName: kept.owner_name ?? null,
    ownerInWorkspace: kept.owner_in_workspace !== false,
    keptAt: kept.kept_at ?? null,
    reason: KEPT_REASONS.find((reason) => reason === kept.reason) ?? null,
  };
}

/**
 * A server from before sharing sends none of the sharing fields, and every
 * skill it lists is the caller's own private one: the defaults say that.
 */
function mapSummary(r: SkillSummaryJson): LibrarySkillSummary {
  return {
    id: r.id,
    slug: r.slug,
    title: r.title,
    description: r.description,
    ownerId: r.owner_id,
    ownerName: r.owner_name ?? null,
    ownerInWorkspace: r.owner_in_workspace !== false,
    readVisibility: r.read_visibility === 'public' ? 'public' : 'private',
    canEdit: r.can_edit !== false,
    hasScripts: r.has_scripts === true,
    attachedAgentsCount: r.attached_agents_count ?? 0,
    othersAgentsCount: r.others_agents_count ?? null,
    othersPeopleCount: r.others_people_count ?? null,
    ...(r.rooms_count !== undefined ? { roomsCount: r.rooms_count } : {}),
    kept: mapKept(r.kept),
    hiddenBySharingOff: r.hidden_by_sharing_off === true,
    fileCount: r.file_count ?? 1,
    sourceKind: r.source_kind ?? null,
    importedAt: r.imported_at ?? null,
    deliveryWarning: r.delivery_warning ?? null,
    delivery: {
      status: typeof r.status === 'string' ? r.status : null,
      deviceCode: typeof r.device_code === 'string' ? r.device_code : null,
    },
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
    })),
    ...(r.rooms !== undefined ? { rooms: r.rooms } : {}),
  };
}

function mapImportConfirmation(r: ImportConfirmationJson): SkillImportConfirmation {
  return {
    requiresConfirmation: true,
    previewSha256: r.preview_sha256,
    slug: r.slug,
    suggestedSlug: r.suggested_slug,
    existingSkillId: r.existing_skill_id ?? null,
    title: r.title,
    description: r.description,
    sourceKind: r.source_kind,
    files: r.files.map((f) => ({
      path: f.path,
      sizeBytes: f.size_bytes,
      runnable: f.runnable === true,
    })),
    totalSizeBytes: r.total_size_bytes,
    skippedFiles: r.skipped_files ?? [],
  };
}

function mapReimportConfirmation(r: ReimportConfirmationJson): SkillReimportConfirmation {
  return {
    requiresConfirmation: true,
    previewSha256: r.preview_sha256,
    skillId: r.skill_id,
    slug: r.slug,
    title: r.title,
    sourceKind: r.source_kind,
    fileCount: r.file_count,
    totalSizeBytes: r.total_size_bytes,
    files: r.files.map((f) => ({
      path: f.path,
      sizeBytes: f.size_bytes,
      runnable: f.runnable === true,
    })),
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

// Hard ceilings so even a misconfigured or malicious server cannot force
// the main process to read unbounded files into memory.
const HARD_MAX_UPLOAD_BYTES = 100 * 1024 * 1024;
const HARD_MAX_FILE_BYTES = 10 * 1024 * 1024;
const HARD_MAX_TOTAL_BYTES = 50 * 1024 * 1024;
const HARD_MAX_EXTRA_FILES = 200;
const HARD_MAX_SKILLS_PER_AGENT = 200;

function clampPositiveInt(value: unknown, fallback: number, ceiling: number): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 1) {
    return fallback;
  }
  return Math.min(Math.floor(value), ceiling);
}

export async function fetchSkillLimits(server: SwitchServer): Promise<SkillLimits> {
  try {
    const res = await gatewayFetch(server, '/skills/limits', { authenticated: true });
    const r = (await res.json()) as SkillLimitsJson;
    return {
      uploadMaxBytes: clampPositiveInt(
        r.upload_max_bytes,
        DEFAULT_SKILL_LIMITS.uploadMaxBytes,
        HARD_MAX_UPLOAD_BYTES
      ),
      maxSkillBytes: clampPositiveInt(
        r.max_skill_bytes,
        DEFAULT_SKILL_LIMITS.maxSkillBytes,
        HARD_MAX_FILE_BYTES
      ),
      maxFileBytes: clampPositiveInt(
        r.max_file_bytes,
        DEFAULT_SKILL_LIMITS.maxFileBytes,
        HARD_MAX_FILE_BYTES
      ),
      maxTotalBytes: clampPositiveInt(
        r.max_total_bytes,
        DEFAULT_SKILL_LIMITS.maxTotalBytes,
        HARD_MAX_TOTAL_BYTES
      ),
      maxExtraFiles: clampPositiveInt(
        r.max_extra_files,
        DEFAULT_SKILL_LIMITS.maxExtraFiles,
        HARD_MAX_EXTRA_FILES
      ),
      maxSkillsPerAgent: clampPositiveInt(
        r.max_skills_per_agent,
        DEFAULT_SKILL_LIMITS.maxSkillsPerAgent,
        HARD_MAX_SKILLS_PER_AGENT
      ),
      ...(r.max_skills_per_room !== undefined
        ? {
            maxSkillsPerRoom: clampPositiveInt(
              r.max_skills_per_room,
              ROOM_SKILL_LIMIT,
              HARD_MAX_SKILLS_PER_AGENT
            ),
          }
        : {}),
    };
  } catch {
    return DEFAULT_SKILL_LIMITS;
  }
}

/**
 * The caller's skills, or with `scope` "all" those plus every skill shared
 * with the workspace. Leave `scope` out for a server that can't share: it
 * lists the caller's own either way.
 */
export async function fetchSkills(
  server: SwitchServer,
  scope?: SkillListScope,
  /** Add the copies the caller keeps of skills other people stopped sharing. For the Library list only. */
  includeKept = false
): Promise<LibrarySkillSummary[]> {
  const query = new URLSearchParams();
  if (scope) query.set('scope', scope);
  if (includeKept) query.set('include_kept', 'true');
  const path = query.size > 0 ? `/skills?${query.toString()}` : '/skills';
  const res = await gatewayFetch(server, path, { authenticated: true });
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

async function postSkillAction(
  server: SwitchServer,
  skillId: string,
  action: 'share' | 'unshare' | 'duplicate'
): Promise<LibrarySkillDetail> {
  const res = await gatewayFetch(server, `/skills/${encodeURIComponent(skillId)}/${action}`, {
    method: 'POST',
    authenticated: true,
    long: true,
  });
  return mapDetail((await res.json()) as SkillDetailJson);
}

/** Let everyone in the workspace see the skill and attach it to their agents. */
export const shareSkill = (server: SwitchServer, skillId: string) =>
  postSkillAction(server, skillId, 'share');

/** Make the skill private again. Other people's agents keep a copy that gets no updates. */
export const unshareSkill = (server: SwitchServer, skillId: string) =>
  postSkillAction(server, skillId, 'unshare');

/** A private skill of the caller's own with the same files as one they can read. */
export const duplicateSkill = (server: SwitchServer, skillId: string) =>
  postSkillAction(server, skillId, 'duplicate');

/** Whether the workspace lets members share skills. */
export async function fetchSkillSharingSetting(server: SwitchServer): Promise<SkillSharingSetting> {
  const res = await gatewayFetch(server, '/skills/sharing-setting', { authenticated: true });
  const body = (await res.json()) as { members_can_share_skills: boolean };
  return { membersCanShareSkills: body.members_can_share_skills };
}

/** How many agents of how many people removing the skill would take it off. Workspace admins only. */
export async function fetchSkillRemovalPreview(
  server: SwitchServer,
  skillId: string
): Promise<SkillRemovalPreview> {
  const res = await gatewayFetch(server, `/skills/${encodeURIComponent(skillId)}/removal-preview`, {
    authenticated: true,
  });
  const body = (await res.json()) as {
    title: string;
    agents_count: number;
    people_count: number;
    rooms_count?: number;
  };
  return {
    title: body.title,
    agentsCount: body.agents_count,
    peopleCount: body.people_count,
    ...(body.rooms_count !== undefined ? { roomsCount: body.rooms_count } : {}),
  };
}

/** Delete a shared skill and every copy kept of it, off every agent. Workspace admins only. */
export async function removeSkillFromWorkspace(
  server: SwitchServer,
  skillId: string
): Promise<SkillRemovalResult> {
  const res = await gatewayFetch(
    server,
    `/skills/${encodeURIComponent(skillId)}/remove-from-workspace`,
    { method: 'POST', authenticated: true, long: true }
  );
  const body = (await res.json()) as {
    agents_count: number;
    people_count: number;
    source_deleted: boolean;
    owner_kept?: boolean;
    owner_name?: string | null;
  };
  return {
    agentsCount: body.agents_count,
    peopleCount: body.people_count,
    sourceDeleted: body.source_deleted,
    ownerKept: body.owner_kept === true,
    ownerName: body.owner_name ?? null,
  };
}

/** The caller's notices of skills a workspace admin removed, newest first. */
export async function fetchSkillRemovalNotices(
  server: SwitchServer
): Promise<SkillRemovalNotice[]> {
  const res = await gatewayFetch(server, '/skills/removal-notices', { authenticated: true });
  const rows = (await res.json()) as {
    id: string;
    skill_id: string;
    skill_title: string;
    skill_slug: string;
    was_owner: boolean;
    agents: { id: string; name: string }[];
    removed_at: string;
  }[];
  return rows.map((r) => ({
    id: r.id,
    skillId: r.skill_id,
    skillTitle: r.skill_title,
    skillSlug: r.skill_slug,
    wasOwner: r.was_owner,
    agents: r.agents,
    removedAt: r.removed_at,
  }));
}

export async function dismissSkillRemovalNotice(
  server: SwitchServer,
  noticeId: string
): Promise<void> {
  await gatewayFetch(server, `/skills/removal-notices/${encodeURIComponent(noticeId)}`, {
    method: 'DELETE',
    authenticated: true,
  });
}

/** A lone .md picked for import that Console refuses before uploading: no
 * skill header, or too big for a SKILL.md. Its message is the sentence the
 * import dialog shows. */
export class SkillFileRefusedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'SkillFileRefusedError';
  }
}

async function buildImportFormData(
  source: SkillImportSource,
  fields: Record<string, string>,
  limits: SkillLimits
): Promise<{ form: FormData; mdText?: string }> {
  const form = new FormData();
  for (const [k, v] of Object.entries(fields)) {
    form.append(k, v);
  }
  if (source.kind === 'zip') {
    const confinedZip = await confineUserSkillPath(source.filePath, {
      kind: 'zip',
      allowPickedFile: true,
    });
    const tooLargeMessage = `That zip is too big to upload (more than ${formatSkillBytes(limits.uploadMaxBytes)}).`;
    const raw = await readRegularFileNoFollow(confinedZip, {
      maxBytes: limits.uploadMaxBytes,
      tooLargeMessage,
    });
    const filename = path.basename(confinedZip);
    form.append('file', new Blob([new Uint8Array(raw)], { type: 'application/zip' }), filename);
    return { form };
  }

  if (source.kind === 'md') {
    // A lone skill file goes up as a one-file folder holding SKILL.md, so the
    // server's folder checks and naming apply. Without a header the server
    // would name it after the file, so refuse it here.
    const confinedMd = await confineUserSkillPath(source.filePath, {
      kind: 'md',
      allowPickedFile: true,
    });
    // The size is checked before anything is read.
    const raw = await readRegularFileNoFollow(confinedMd, {
      maxBytes: limits.maxSkillBytes,
    }).catch((err: unknown) => {
      if (err instanceof SkillFileTooLargeError) {
        throw new SkillFileRefusedError(skillFileTooBigMessage(limits.maxSkillBytes));
      }
      throw err;
    });
    const mdText = raw.toString('utf8');
    const headerProblem = skillHeaderProblem(mdText);
    if (headerProblem) {
      throw new SkillFileRefusedError(headerProblem);
    }
    // No folder_name: a SKILL.md with no name of its own must not be named
    // after the file. The server falls back to "imported-skill" instead.
    form.append('paths', 'SKILL.md');
    form.append('files', new Blob([new Uint8Array(raw)], { type: 'text/plain' }), 'SKILL.md');
    return { form, mdText };
  }

  if (source.kind === 'mdText') {
    // Read by the renderer from a drop: no path is opened here. The same
    // size cap and header check apply as to a picked .md.
    const mdText = typeof source.text === 'string' ? source.text : '';
    if (Buffer.byteLength(mdText, 'utf8') > limits.maxSkillBytes) {
      throw new SkillFileRefusedError(skillFileTooBigMessage(limits.maxSkillBytes));
    }
    const headerProblem = skillHeaderProblem(mdText);
    if (headerProblem) {
      throw new SkillFileRefusedError(headerProblem);
    }
    form.append('paths', 'SKILL.md');
    form.append('files', new Blob([mdText], { type: 'text/plain' }), 'SKILL.md');
    return { form, mdText };
  }

  const folder = await readSkillFolderSafe(source.dirPath, { limits });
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
  return { form };
}

export async function importSkill(
  server: SwitchServer,
  params: {
    source: SkillImportSource;
    preview?: boolean;
    confirm?: boolean;
    confirmSkipped?: boolean;
    previewSha256?: string;
  }
): Promise<SkillImportOutcome> {
  const limits = await fetchSkillLimits(server);
  const { form, mdText } = await buildImportFormData(
    params.source,
    {
      ...(params.preview ? { preview: 'true' } : {}),
      ...(params.confirm ? { confirm: 'true' } : {}),
      ...(params.confirmSkipped ? { confirm_skipped: 'true' } : {}),
      ...(params.previewSha256 ? { preview_sha256: params.previewSha256 } : {}),
    },
    limits
  );
  const res = await gatewayFetch(server, '/skills/import', {
    method: 'POST',
    authenticated: true,
    long: true,
    formData: form,
  });
  const data = (await res.json()) as ImportConfirmationJson | SkillDetailJson;
  if ('requires_confirmation' in data && data.requires_confirmation) {
    // The server found no name in the .md's header after all.
    if (mdText !== undefined && isFallbackSkillName(data.slug, mdText)) {
      throw new SkillFileRefusedError(SKILL_HEADER_MISSING_MESSAGE);
    }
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
    previewSha256?: string;
  }
): Promise<SkillReimportOutcome> {
  const limits = await fetchSkillLimits(server);
  const endpoint = `/skills/${encodeURIComponent(skillId)}/reimport`;
  const { form } = await buildImportFormData(
    params.source,
    {
      confirm: params.confirm ? 'true' : 'false',
      ...(params.previewSha256 ? { preview_sha256: params.previewSha256 } : {}),
    },
    limits
  );
  const res = await gatewayFetch(server, endpoint, {
    method: 'POST',
    authenticated: true,
    long: true,
    formData: form,
  });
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

export async function fetchAgentRoomSkills(
  server: SwitchServer,
  agentId: string
): Promise<LibraryAgentRoomSkills[]> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/room-skills`, {
    authenticated: true,
  });
  const data = (await res.json()) as AgentRoomSkillsJson[];
  return data.map((room) => ({
    roomId: room.room_id,
    roomName: room.room_name,
    bridge: room.bridge ?? null,
    skills: room.skills.map((skill) => ({
      id: skill.id,
      name: skill.name,
      slug: skill.slug || skill.name,
      title: skill.title,
      description: skill.description,
      owner: { id: skill.owner.id, name: skill.owner.name ?? null },
      shared: skill.shared,
      onlyOwnerAgents: skill.only_owner_agents,
      hasScripts: skill.has_scripts,
      status: skill.status,
    })),
  }));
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

const roomSkillPath = (roomId: string, skillId?: string) =>
  `/rooms/${encodeURIComponent(roomId)}/skills${skillId === undefined ? '' : `/${encodeURIComponent(skillId)}`}`;

/** The skills on a room the caller may use, with what each sends to the agents there. */
export async function fetchRoomSkills(server: SwitchServer, roomId: string): Promise<RoomSkill[]> {
  const res = await gatewayFetch(server, roomSkillPath(roomId), { authenticated: true });
  return (await res.json()) as RoomSkill[];
}

export async function attachSkillToRoom(
  server: SwitchServer,
  roomId: string,
  skillId: string
): Promise<RoomSkill> {
  const res = await gatewayFetch(server, roomSkillPath(roomId, skillId), {
    method: 'POST',
    authenticated: true,
  });
  return (await res.json()) as RoomSkill;
}

export async function detachSkillFromRoom(
  server: SwitchServer,
  roomId: string,
  skillId: string
): Promise<void> {
  await gatewayFetch(server, roomSkillPath(roomId, skillId), {
    method: 'DELETE',
    authenticated: true,
  });
}

/** The rooms the caller may put a skill on, with what would stop each. */
export async function fetchSkillRoomCandidates(
  server: SwitchServer,
  skillId: string
): Promise<SkillRoomCandidate[]> {
  const res = await gatewayFetch(server, `/skills/${encodeURIComponent(skillId)}/room-candidates`, {
    authenticated: true,
  });
  return (await res.json()) as SkillRoomCandidate[];
}
