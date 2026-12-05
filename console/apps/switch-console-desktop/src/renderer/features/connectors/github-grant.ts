import type { GitHubConnection } from '@shared/core/switch-servers/github-connection';

/**
 * What an agent's GitHub access names: one installation of the App, some of
 * its repositories, and whether the agent may push. Pure: the picker, the
 * Add agent panel and the agent's own form all build on this.
 */

export type GitHubAccess = 'read' | 'write';

const GITHUB_ACCESS_OPTIONS = [
  { value: 'read', label: 'Read' },
  { value: 'write', label: 'Read and push' },
] as const;

/**
 * The access choices, pushing disabled where the server says GitHub can be
 * granted for reading only (`read_only_reason`: its App lacks the write
 * permissions), whose reason the picker shows beside them.
 */
export function githubAccessOptions(
  readOnlyReason: string | null
): { value: GitHubAccess; label: string; disabled: boolean }[] {
  return GITHUB_ACCESS_OPTIONS.map((option) => ({
    ...option,
    disabled: option.value === 'write' && readOnlyReason !== null,
  }));
}

export type ConnectedGitHub = Extract<GitHubConnection, { status: 'connected' }>;
export type GitHubInstallation = ConnectedGitHub['installations'][number];
export type GitHubRepository = GitHubInstallation['repositories'][number];

/** The connection where it is one, so its installations can be read. */
export function connectedGitHub(data: GitHubConnection | undefined): ConnectedGitHub | null {
  return data !== undefined && data.status === 'connected' ? data : null;
}

export interface GitHubGrantChoice {
  installationId: number | null;
  repositoryIds: number[];
  access: GitHubAccess;
}

/** The choice to start from: the first installation, no repositories, read only. */
export function emptyGitHubGrant(github: GitHubConnection | undefined): GitHubGrantChoice {
  const installation = github?.status === 'connected' ? github.installations[0] : undefined;
  return { installationId: installation?.id ?? null, repositoryIds: [], access: 'read' };
}

export function chosenInstallation(
  github: ConnectedGitHub,
  choice: GitHubGrantChoice
): GitHubInstallation | undefined {
  return github.installations.find((candidate) => candidate.id === choice.installationId);
}

/** The resources a grant with this choice sends; null until it names a repository. */
export function githubGrantResources(
  choice: GitHubGrantChoice
): { installation_id: number; repository_ids: number[] } | null {
  if (choice.installationId === null || choice.repositoryIds.length === 0) return null;
  return { installation_id: choice.installationId, repository_ids: choice.repositoryIds };
}

/** The choice for another installation: its repositories are different ones. */
export function withInstallation(choice: GitHubGrantChoice, id: number | null): GitHubGrantChoice {
  return { ...choice, installationId: id, repositoryIds: [] };
}
