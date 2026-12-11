import {
  type ConnectionAgent,
  type ConnectionCatalogEntry,
  githubThroughApp,
} from '@shared/core/switch-servers/connection-catalog';
import type { GrantReach, GrantRepository } from '@shared/core/switch-servers/service-grants';

/** How a card's status line reads: a grant to fix, or one paused while GitHub is on a token. */
export type GrantTone = 'warning' | 'paused';

export type GrantTrouble = { text: string; tone: GrantTone; fixable: boolean };

/**
 * The status line for a GitHub grant's repositories as Switch last checked
 * them; null for one that reaches every repository it chose.
 */
export function reachTrouble(reach: GrantReach): GrantTrouble | null {
  if (reach.state === 'partial') {
    const reached = reach.repositories.filter((r) => r.state === 'ok').length;
    return {
      text: `Partial access · ${reached} of ${reach.repositories.length} repositories`,
      tone: 'warning',
      fixable: true,
    };
  }
  if (reach.state === 'no_access') return { text: 'No access', tone: 'warning', fixable: true };
  return null;
}

/**
 * What an agent's card on a connector's page says of its grant; null where
 * there is nothing to say. A sign-in that needs mending says nothing here:
 * the page's own notice and Reconnect come first.
 */
export function grantTrouble(
  agent: Pick<ConnectionAgent, 'granted' | 'grant' | 'account_changed'>,
  connection: Pick<ConnectionCatalogEntry, 'name' | 'slug' | 'pass_through' | 'status'>
): GrantTrouble | null {
  if (!agent.granted || connection.status !== 'connected') return null;
  if (agent.account_changed === true)
    return {
      text: `No access · granted as another ${connection.name} account`,
      tone: 'warning',
      fixable: true,
    };
  const reach = agent.grant?.reach;
  if (connection.slug !== 'github' || !reach) return null;
  // Granted through the App, while GitHub is on a pasted token: the page
  // offers the way back, so the card has nothing to fix.
  if (!githubThroughApp(connection))
    return { text: 'Paused while GitHub is on a token', tone: 'paused', fixable: false };
  return reachTrouble(reach);
}

/** The one notice over the cards, naming the person's agents whose grants need fixing. */
export function fixNotice(service: string, names: string[]): string | null {
  if (names.length === 0) return null;
  return names.length === 1
    ? `${names[0]} can't reach everything it was granted on ${service}.`
    : `${names.length} of your agents can't reach everything they were granted on ${service}.`;
}

/** Said when the organization's or the server's GitHub App was replaced; null otherwise. */
export function replacedAppNotice(
  connection: Pick<ConnectionCatalogEntry, 'slug' | 'status' | 'reconnect_code' | 'app_source'>,
  agents: number
): { title: string; description: string } | null {
  if (connection.status !== 'needs_reauthorization') return null;
  if (connection.slug !== 'github' || connection.reconnect_code !== 'client_replaced') return null;
  return {
    title: `${connection.app_source === 'organization' ? 'Your organization' : 'Switch'} changed its GitHub App`,
    description:
      agents === 0
        ? 'Reconnect to keep using GitHub.'
        : `Reconnect to restore access for ${agents === 1 ? '1 agent' : `${agents} agents`}. ${agents === 1 ? 'Its' : 'Their'} repositories stay as they were.`,
  };
}

/** Said in the token step when GitHub, signed in through its App, is connected with a token instead. */
export const SWITCH_TO_TOKEN_NOTE =
  "This replaces your GitHub App sign-in. Your agents keep their grants, but a token can't be limited to their repositories, so those grants give no access until you sign in with the GitHub App again.";

/** A repository by its full name, or by its number where GitHub no longer names it. */
export function repositoryLabel(repository: Pick<GrantRepository, 'id' | 'name'>): string {
  return repository.name ?? `repository ${repository.id}`;
}

function ownerOf(repository: Pick<GrantRepository, 'name'>): string {
  return repository.name?.split('/')[0] ?? 'its account';
}

/** Why a repository is missing, in a line its owner can act on. */
export function missingReasonLine(repository: Pick<GrantRepository, 'name' | 'reason'>): string {
  const owner = ownerOf(repository);
  switch (repository.reason) {
    case 'not_in_installation':
      return `The App is installed on ${owner}, but not given this repository.`;
    case 'app_not_installed':
      return `The App isn't installed on ${owner}.`;
    case 'sso_hidden':
      return `${owner} uses single sign-on, and your GitHub sign-in isn't authorized for it.`;
    case 'suspended':
      return `The App's installation on ${owner} is suspended.`;
    case 'other_account':
      return "The App reaches it, but through another account's installation than the rest of this grant's repositories.";
    case 'not_writable':
      return 'You can no longer push to it, and this grant is for read and write.';
    case 'unreachable':
      return 'GitHub no longer shows it to you: it may have been deleted, renamed or made private, or your access removed.';
    default:
      return "The App doesn't reach it now.";
  }
}

/** What to do about a missing repository on GitHub, where there is a page for it. */
export function fixLabel(reason: string | null): string | null {
  if (reason === 'app_not_installed') return 'Install on GitHub';
  if (reason === 'not_in_installation') return 'Add on GitHub';
  if (reason === 'suspended') return 'Open on GitHub';
  return null;
}

/** What dropping a repository from a grant means, asked before it is done. */
export function dropNote(agentName: string): string {
  return `Drop it from ${agentName}'s grant? You can grant it again later.`;
}

/** Why a grant made for another account gives no access. */
export function accountChangedIntro(
  agentName: string,
  service: string,
  login: string | null
): string {
  const now = login
    ? `You're connected as ${login} now`
    : `Another ${service} account is connected now`;
  return `${agentName} was granted as another ${service} account. ${now}, so it has no access.`;
}
