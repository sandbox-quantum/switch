import { type QueryClient, queryOptions } from '@tanstack/react-query';
import { rpc } from '@renderer/lib/ipc';
import type { SkillListScope } from '@shared/core/switch-servers/skills';
import { RpcError } from '@shared/lib/ipc/rpc-error';

/**
 * The caller's own skills, as a server that can't share lists them. Every
 * scoped list's key starts with it, so invalidating it refreshes them all.
 */
export const skillsListKey = (workspaceId: string) => ['library-skills', workspaceId] as const;

/** One scope's list. Each scope has its own, so switching never shows the other's cards. */
export const skillsScopeKey = (workspaceId: string, scope: SkillListScope) =>
  [...skillsListKey(workspaceId), scope] as const;

/** The Library list's own: it also holds the copies the person keeps, which nothing that attaches may offer. */
export const librarySkillsKey = (workspaceId: string, scope: SkillListScope) =>
  [...skillsScopeKey(workspaceId, scope), 'with-kept'] as const;

export const skillDetailKey = (workspaceId: string, skillId: string) =>
  ['library-skill', workspaceId, skillId] as const;

/**
 * Shared query options for reading a single skill's detail (used by both the
 * titlebar breadcrumb and the skill detail page so they share one cache entry
 * and never retry a 404 "not found" response).
 */
export function skillDetailQueryOptions(
  workspaceId: string | null,
  skillId: string | null | undefined,
  enabled = true
) {
  return queryOptions({
    queryKey: skillDetailKey(workspaceId ?? '', skillId ?? ''),
    queryFn: () =>
      rpc.workspaces.getSkill({
        workspaceId: workspaceId as string,
        skillId: skillId as string,
      }),
    enabled: enabled && workspaceId !== null && Boolean(skillId),
    retry: (failures, err) => !isSkillNotFound(err) && failures < 3,
  });
}

export const agentSkillsKey = (workspaceId: string, agentId: string) =>
  ['agent-skills', workspaceId, agentId] as const;

export const agentRoomSkillsKey = (workspaceId: string, agentId: string) =>
  ['agent-room-skills', workspaceId, agentId] as const;

/** Whether the workspace lets members share skills. */
export const skillSharingKey = (workspaceId: string) => ['skill-sharing', workspaceId] as const;

/** The caller's notices of skills a workspace admin removed. */
export const removalNoticesKey = (workspaceId: string) =>
  ['skill-removal-notices', workspaceId] as const;

/** Everything that shows skills reads again: the lists, each skill's page, each agent's
 * section, the sharing switch and the removal notices. */
export async function invalidateSkills(queryClient: QueryClient, workspaceId: string) {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: skillsListKey(workspaceId) }),
    queryClient.invalidateQueries({ queryKey: ['library-skill', workspaceId] }),
    queryClient.invalidateQueries({ queryKey: ['agent-skills', workspaceId] }),
    queryClient.invalidateQueries({ queryKey: ['agent-room-skills', workspaceId] }),
    // A room's Skills section, the rooms a skill can go on (which depend on
    // its short name) and a room's attach picker.
    queryClient.invalidateQueries({ queryKey: ['room-skills', workspaceId] }),
    queryClient.invalidateQueries({ queryKey: ['skill-room-candidates', workspaceId] }),
    queryClient.invalidateQueries({ queryKey: ['room-skill-library', workspaceId] }),
    queryClient.invalidateQueries({ queryKey: skillSharingKey(workspaceId) }),
    queryClient.invalidateQueries({ queryKey: removalNoticesKey(workspaceId) }),
  ]);
}

/**
 * Whether the server said there is no such skill. It says the same for one
 * that was made private or deleted as for an id that never existed. Attaching
 * can also fail for a missing agent, which is a different thing to tell.
 */
export function isSkillNotFound(error: unknown): boolean {
  return (
    error instanceof RpcError &&
    error.numberField('status') === 404 &&
    error.stringField('detail') !== 'Agent not found'
  );
}
