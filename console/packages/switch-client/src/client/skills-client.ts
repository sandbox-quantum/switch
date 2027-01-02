import type {
  AgentRoomSkills,
  RoomSkill,
  SkillCreateInput,
  SkillDetail,
  SkillImportConfirmation,
  SkillLimitsResponse,
  SkillReimportConfirmation,
  SkillReimportResult,
  SkillRemovalNotice,
  SkillRemovalPreview,
  SkillRemovalResult,
  SkillRoomCandidate,
  SkillSharingSetting,
  SkillSummary,
  SkillUpdateInput,
  WebSkillImportSource,
} from '../contracts/skills';
import type { ChatsClientDeps, ChatsRequest } from './chats-client';

const skillPath = (id: string) => `/skills/${encodeURIComponent(id)}`;
const roomSkillsPath = (roomId: string, skillId?: string) =>
  `/rooms/${encodeURIComponent(roomId)}/skills${skillId === undefined ? '' : `/${encodeURIComponent(skillId)}`}`;
const agentSkillPath = (agentId: string, skillId: string) =>
  `/agents/${encodeURIComponent(agentId)}/skills/${encodeURIComponent(skillId)}`;

/** The form an import or re-import uploads: a zip, a lone SKILL.md, or a folder's files with their paths. */
function importForm(source: WebSkillImportSource, fields: Record<string, string>): FormData {
  const form = new FormData();
  for (const [key, value] of Object.entries(fields)) form.append(key, value);
  if (source.kind === 'zip') {
    form.append('file', source.file, source.file.name);
    return form;
  }
  if (source.kind === 'md') {
    // No folder_name: a SKILL.md with no name of its own must not be named
    // after the file. The server falls back to "imported-skill" instead.
    form.append('paths', 'SKILL.md');
    form.append('files', source.file, 'SKILL.md');
    return form;
  }
  form.append('folder_name', source.folderName);
  if (source.skippedFiles && source.skippedFiles.length > 0)
    form.append('locally_skipped', JSON.stringify(source.skippedFiles));
  for (const entry of source.entries) {
    form.append('paths', entry.path);
    form.append('files', entry.file, entry.file.name);
  }
  return form;
}

/** The workspace's skills: the Library, sharing and removing them, importing them, and the agents they are attached to. */
export class SkillsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(path: string, request: ChatsRequest = {}): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  async limits(): Promise<SkillLimitsResponse> {
    return this.json('/skills/limits');
  }

  /**
   * The person's skills, and with `all` the ones others in the workspace
   * share. Kept copies of skills others stopped sharing come only with
   * `includeKept`, which only the Library list asks for.
   */
  async list(scope: 'mine' | 'all' | 'hidden', includeKept: boolean): Promise<SkillSummary[]> {
    return this.json(`/skills?scope=${scope}${includeKept ? '&include_kept=true' : ''}`);
  }

  async get(id: string): Promise<SkillDetail> {
    return this.json(skillPath(id));
  }

  async create(input: SkillCreateInput): Promise<SkillDetail> {
    return this.json('/skills', { method: 'POST', body: input, slow: true });
  }

  async update(id: string, input: SkillUpdateInput): Promise<SkillDetail> {
    return this.json(skillPath(id), { method: 'PATCH', body: input, slow: true });
  }

  async delete(id: string): Promise<void> {
    await this.deps.call(skillPath(id), { method: 'DELETE' });
  }

  async share(id: string): Promise<SkillDetail> {
    return this.json(`${skillPath(id)}/share`, { method: 'POST' });
  }

  async unshare(id: string): Promise<SkillDetail> {
    return this.json(`${skillPath(id)}/unshare`, { method: 'POST' });
  }

  /** A private copy of a skill the person can read, in their own Library. */
  async duplicate(id: string): Promise<SkillDetail> {
    return this.json(`${skillPath(id)}/duplicate`, { method: 'POST' });
  }

  /**
   * Imports a skill. With `preview` the server only says what it would make;
   * a later call with `confirm` (and the preview's `previewSha256`) makes it.
   */
  async import(
    source: WebSkillImportSource,
    options: {
      preview?: boolean;
      confirm?: boolean;
      confirmSkipped?: boolean;
      previewSha256?: string;
      signal?: AbortSignal;
    }
  ): Promise<SkillImportConfirmation | SkillDetail> {
    const formData = importForm(source, {
      ...(options.preview ? { preview: 'true' } : {}),
      ...(options.confirm ? { confirm: 'true' } : {}),
      ...(options.confirmSkipped ? { confirm_skipped: 'true' } : {}),
      ...(options.previewSha256 ? { preview_sha256: options.previewSha256 } : {}),
    });
    return this.json('/skills/import', {
      method: 'POST',
      formData,
      slow: true,
      ...(options.signal ? { signal: options.signal } : {}),
    });
  }

  /** Replaces a skill's files from a new upload: first what would change, then, with `confirm`, the change. */
  async reimport(
    skillId: string,
    source: WebSkillImportSource,
    options: { confirm?: boolean; previewSha256?: string; signal?: AbortSignal }
  ): Promise<SkillReimportConfirmation | SkillReimportResult> {
    const formData = importForm(source, {
      confirm: options.confirm ? 'true' : 'false',
      ...(options.previewSha256 ? { preview_sha256: options.previewSha256 } : {}),
    });
    return this.json(`${skillPath(skillId)}/reimport`, {
      method: 'POST',
      formData,
      slow: true,
      ...(options.signal ? { signal: options.signal } : {}),
    });
  }

  /** Whether the workspace lets members share skills; with `impact`, an admin also learns how many agents turning it off would affect. */
  async sharingSetting(impact: boolean): Promise<SkillSharingSetting> {
    return this.json(`/skills/sharing-setting${impact ? '?impact=true' : ''}`);
  }

  async setSharingSetting(on: boolean): Promise<SkillSharingSetting> {
    return this.json('/skills/sharing-setting', {
      method: 'PUT',
      body: { members_can_share_skills: on },
    });
  }

  /** What removing a shared skill from the workspace would take away, for an admin. */
  async removalPreview(id: string): Promise<SkillRemovalPreview> {
    return this.json(`${skillPath(id)}/removal-preview`);
  }

  async removeFromWorkspace(id: string): Promise<SkillRemovalResult> {
    return this.json(`${skillPath(id)}/remove-from-workspace`, { method: 'POST' });
  }

  /** The skills an admin removed that the person had, until they dismiss each. */
  async removalNotices(): Promise<SkillRemovalNotice[]> {
    return this.json('/skills/removal-notices');
  }

  async dismissRemovalNotice(id: string): Promise<void> {
    await this.deps.call(`/skills/removal-notices/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  async agentSkills(agentId: string): Promise<SkillSummary[]> {
    return this.json(`/agents/${encodeURIComponent(agentId)}/skills`);
  }

  async attachToAgent(agentId: string, skillId: string): Promise<SkillSummary> {
    return this.json(agentSkillPath(agentId, skillId), { method: 'POST' });
  }

  async detachFromAgent(agentId: string, skillId: string): Promise<void> {
    await this.deps.call(agentSkillPath(agentId, skillId), { method: 'DELETE' });
  }

  /** The room's skills the person may use, with what each agent in it is sent. */
  async roomSkills(roomId: string): Promise<RoomSkill[]> {
    return this.json(roomSkillsPath(roomId));
  }

  async attachToRoom(roomId: string, skillId: string): Promise<RoomSkill> {
    return this.json(roomSkillsPath(roomId, skillId), { method: 'POST' });
  }

  async detachFromRoom(roomId: string, skillId: string): Promise<void> {
    await this.deps.call(roomSkillsPath(roomId, skillId), { method: 'DELETE' });
  }

  /** For the agent's owner: what each of its rooms gives it, by room. */
  async agentRoomSkills(agentId: string): Promise<AgentRoomSkills[]> {
    return this.json(`/agents/${encodeURIComponent(agentId)}/room-skills`);
  }

  /** The rooms the person may put a skill on, with what would stop each. */
  async roomCandidates(skillId: string): Promise<SkillRoomCandidate[]> {
    return this.json(`${skillPath(skillId)}/room-candidates`);
  }
}
