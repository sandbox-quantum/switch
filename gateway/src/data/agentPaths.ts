export function agentPath(agentId: string): string {
  return `/chats/agents/${encodeURIComponent(agentId)}`;
}
