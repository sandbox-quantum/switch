import { createHash } from 'node:crypto';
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

/**
 * A fingerprint of a set of local-app MCP servers: every server's name,
 * transport, URL, and headers (the broker token included), plus the guarded
 * connector list, canonicalized so entry order does not matter. Empty when
 * there are no servers. A running agent host reads its servers only when it
 * starts, so reconcile compares this against the signature its saved
 * configuration holds and restarts it when the broker's endpoints moved
 * (a Console restart binds new ports and tokens).
 */
export function localAppMcpSignature(
  servers:
    | {
        mcpServers: Record<
          string,
          {
            transport?: string;
            url?: string;
            command?: string;
            headers?: Record<string, string>;
          }
        >;
        connectorMcpServers: readonly string[];
      }
    | undefined
): string {
  if (!servers || Object.keys(servers.mcpServers).length === 0) return '';
  const canonical = [
    ...Object.entries(servers.mcpServers)
      .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
      .map(([name, spec]) => {
        const headers = Object.entries(spec.headers ?? {})
          .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
          .map(([key, value]) => `${key}:${value}`)
          .join(',');
        return `${name}|${spec.transport ?? ''}|${spec.url ?? spec.command ?? ''}|${headers}`;
      }),
    `#${[...servers.connectorMcpServers].sort().join(',')}`,
  ].join(';');
  return createHash('sha256').update(canonical).digest('hex').slice(0, 16);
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
