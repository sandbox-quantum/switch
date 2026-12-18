import { readFile } from 'node:fs/promises';
import type { HttpMcpServerSpec } from '@switch-console/agent-providers';

/**
 * Where Console publishes the local-apps broker's MCP servers for managed
 * sessions on this machine. Console sets it in the embedded controller's
 * launch environment; a standalone controller never sees it and attaches
 * no local-app servers.
 */
export const LOCAL_APPS_MCP_FILE_ENV = 'SWITCH_LOCAL_APPS_MCP_FILE';

export interface LocalAppMcpServers {
  mcpServers: Record<string, HttpMcpServerSpec>;
  connectorMcpServers: string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function toSpecs(value: unknown): LocalAppMcpServers | undefined {
  if (!isRecord(value)) return undefined;
  const mcpServers: Record<string, HttpMcpServerSpec> = {};
  if (value.mcpServers !== undefined) {
    if (!isRecord(value.mcpServers)) return undefined;
    for (const [name, spec] of Object.entries(value.mcpServers)) {
      if (!isRecord(spec) || spec.transport !== 'http' || typeof spec.url !== 'string') {
        return undefined;
      }
      const headers: Record<string, string> = {};
      if (spec.headers !== undefined) {
        if (!isRecord(spec.headers)) return undefined;
        for (const [key, header] of Object.entries(spec.headers)) {
          if (typeof header !== 'string') return undefined;
          headers[key] = header;
        }
      }
      mcpServers[name] = { transport: 'http', url: spec.url, headers };
    }
  }
  const connectorMcpServers: string[] = [];
  if (value.connectorMcpServers !== undefined) {
    if (!Array.isArray(value.connectorMcpServers)) return undefined;
    for (const name of value.connectorMcpServers) {
      if (typeof name !== 'string') return undefined;
      connectorMcpServers.push(name);
    }
  }
  return { mcpServers, connectorMcpServers };
}

/**
 * The local-app MCP servers for `agentId` in a parsed discovery document:
 * the default entry, with the agent's own entry merged over it. Undefined
 * when the document carries neither, or anything in it is malformed — a
 * broken discovery file must not keep a session from starting.
 */
export function localAppMcpFromDiscovery(
  raw: unknown,
  agentId: string
): LocalAppMcpServers | undefined {
  if (!isRecord(raw) || raw.version !== 1) return undefined;
  const fallback = toSpecs(raw.default);
  const perAgent = isRecord(raw.agents) ? toSpecs(raw.agents[agentId]) : undefined;
  if (fallback === undefined && perAgent === undefined) return undefined;
  return {
    mcpServers: { ...fallback?.mcpServers, ...perAgent?.mcpServers },
    connectorMcpServers: Array.from(
      new Set([...(fallback?.connectorMcpServers ?? []), ...(perAgent?.connectorMcpServers ?? [])])
    ),
  };
}

export async function readLocalAppMcpServers(
  path: string | undefined,
  agentId: string
): Promise<LocalAppMcpServers | undefined> {
  if (!path) return undefined;
  let raw: string;
  try {
    raw = await readFile(path, 'utf8');
  } catch {
    return undefined;
  }
  try {
    return localAppMcpFromDiscovery(JSON.parse(raw), agentId);
  } catch {
    return undefined;
  }
}
