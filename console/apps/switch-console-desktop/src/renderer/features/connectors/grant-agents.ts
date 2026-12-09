import type {
  ConnectionAgent,
  ConnectionCatalogEntry,
} from '@shared/core/switch-servers/connection-catalog';

/** Said of an agent others can address: whoever addresses it would have it act as its owner. */
export const OPEN_AGENT_NOTE = 'Others can address it; it would act as you.';

/**
 * Whether the person adds agents to `entry` from its page: a service a grant
 * simply switches on, and GitHub, whose grant names repositories chosen above
 * the agents. A minted service other than GitHub is granted from the agent's
 * Connections.
 */
export function offersAddAgent(entry: ConnectionCatalogEntry): boolean {
  return entry.pass_through || entry.slug === 'github';
}

/** What the Add agent search says an added agent gets, for a service with no choice to make. */
export function addAgentIntro(entry: ConnectionCatalogEntry): string {
  if (entry.grant_levels && entry.levels_from_vendor)
    return `An agent you add acts as you at ${entry.name}, with Read: only the tools ${entry.name} marks as read-only. Permissions are based on ${entry.name}-provided tool classifications, with additional restrictions enforced by Switch. Give it Read and write from its Connections.`;
  if (entry.grant_levels)
    return `An agent you add acts as you at ${entry.name}, with Read: only the tools that look things up. Give it Read and write from its Connections.`;
  // Keys handed to agents' machines (Marketo's) belong to an API user, not the person.
  if (entry.auth_type === 'api_key' && entry.token_lifetime !== null)
    return `Agents share an integration identity in ${entry.name}. Individual requests are not attributed to your personal account.`;
  return `An agent you add acts as you at ${entry.name}, with what your connection allows.`;
}

/** The count beside the heading: how many of the person's agents use the service. */
export function agentsSummary(count: number): string {
  return `${count} ${count === 1 ? 'agent' : 'agents'}`;
}

/** Whether the agent uses the service: granted it, for the account connected now. */
export function usesService(agent: Pick<ConnectionAgent, 'granted' | 'account_changed'>): boolean {
  return agent.granted && agent.account_changed !== true;
}

/** The agents the search offers: those without the service, matching what was typed. */
export function addableAgents(agents: ConnectionAgent[], filter: string): ConnectionAgent[] {
  const query = filter.trim().toLowerCase();
  return agents.filter(
    (agent) => !usesService(agent) && (query === '' || agent.name.toLowerCase().includes(query))
  );
}

/** What the section says of agents whose grant was made for another account. */
export function staleGrantsText(names: string[], serviceName: string): string {
  const one = names.length === 1;
  return `${names.join(', ')}: granted for another ${serviceName} account, so ${one ? 'it has' : 'they have'} no access now. Turn ${serviceName} on again for ${one ? 'it' : 'them'}.`;
}

/**
 * What the search says when it offers no agent. Null when the person has no
 * agents at all, which the section already says (`noAgentsText`).
 */
export function noAddableAgentsText(
  agents: ConnectionAgent[],
  serviceName: string,
  query: string
): string | null {
  if (query !== '') return `No agent here matches “${query}”.`;
  return agents.length === 0 ? null : `Every one of your agents already uses ${serviceName}.`;
}

/** What the section says when the person has no agents in the workspace. */
export function noAgentsText(serviceName: string): string {
  return `You have no agents in this workspace yet. Once you add one, turn ${serviceName} on for it from the agent's Connectors.`;
}

/** What stands in for the agents on a server that cannot list them. */
export function agentsUnlistedText(serviceName: string): string {
  return `This server can't list your agents here. Turn ${serviceName} on for an agent from the agent's Connectors.`;
}
