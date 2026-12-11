import type {
  LibrarySkillChanges,
  LibrarySkillDetail,
  LibrarySkillInput,
  LibrarySkillSummary,
} from '@shared/core/switch-servers/skills';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { gatewayFetch } from './gateway-client';

type SkillSummaryJson = {
  id: string;
  slug: string;
  title: string;
  description: string;
  owner_id: string;
  owner_name?: string | null;
  attached_agents_count?: number;
  file_count?: number;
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
  }[];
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
