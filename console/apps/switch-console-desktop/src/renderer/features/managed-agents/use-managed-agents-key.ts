/** The react-query key prefix of every managed-agents list for a server. */
export const MANAGED_AGENTS_KEY = 'managed-agents';

/** Outside `MANAGED_AGENTS_KEY`, which every change notice rereads. */
export const agentSecretsKey = (serverId: string) => ['agent-secrets', serverId];
