import type { QueryClient } from '@tanstack/react-query';
import type { SkillScope } from '@shared/core/switch-servers/skills';
import { RpcError } from '@shared/lib/ipc/rpc-error';

/**
 * The caller's own skills, as a server that can't share lists them. Every
 * scoped list's key starts with it, so invalidating it refreshes them all.
 */
export const skillsListKey = (workspaceId: string) => ['library-skills', workspaceId] as const;

/** One scope's list. Each scope has its own, so switching never shows the other's cards. */
export const skillsScopeKey = (workspaceId: string, scope: SkillScope) =>
  [...skillsListKey(workspaceId), scope] as const;

export const skillDetailKey = (workspaceId: string, skillId: string) =>
  ['library-skill', workspaceId, skillId] as const;

export const agentSkillsKey = (workspaceId: string, agentId: string) =>
  ['agent-skills', workspaceId, agentId] as const;

/** Everything that shows skills reads again: the lists, each skill's page and each agent's section. */
export async function invalidateSkills(queryClient: QueryClient, workspaceId: string) {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: skillsListKey(workspaceId) }),
    queryClient.invalidateQueries({ queryKey: ['library-skill', workspaceId] }),
    queryClient.invalidateQueries({ queryKey: ['agent-skills', workspaceId] }),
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
