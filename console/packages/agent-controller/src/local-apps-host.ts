import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { type LocalAppKind, LocalAppsHost } from '@switch-console/local-apps';
import { LOCAL_APPS_MCP_FILE_ENV, type LocalAppMcpServers } from './local-apps-mcp';
import { errorMessage, type Logger } from './log';

export const LOCAL_APPS_ENABLED_ENV = 'SWITCH_LOCAL_APPS_ENABLED';
export const LOCAL_APPS_CONFIG_ENV = 'SWITCH_LOCAL_APPS_CONFIG';
export const LOCAL_APPS_CONFIG_FILENAME = 'local-apps.json';

export interface HeadlessLocalAppsConfig {
  enabled?: boolean;
  runtimeDir?: string;
  artifactsDir?: string;
  unattended?: boolean;
  allowedRoots?: string[];
  reviewerRole?: string;
  agents?: Record<string, { apps: LocalAppKind[] }>;
}

export interface ControllerLocalAppsHandle {
  host: LocalAppsHost;
  config: HeadlessLocalAppsConfig;
  getMcpServers(agentId: string): Promise<LocalAppMcpServers | undefined>;
  stop(): Promise<void>;
}

async function loadHeadlessConfig(
  dataDir: string,
  env: NodeJS.ProcessEnv
): Promise<HeadlessLocalAppsConfig | null> {
  if (env[LOCAL_APPS_MCP_FILE_ENV]) {
    // Embedded Console owns the broker and publishes local-apps-mcp.json.
    return null;
  }

  const explicitPath = env[LOCAL_APPS_CONFIG_ENV];
  const defaultPath = join(dataDir, LOCAL_APPS_CONFIG_FILENAME);
  const configPath = explicitPath ?? (existsSync(defaultPath) ? defaultPath : null);

  if (configPath) {
    const raw = await readFile(configPath, 'utf8');
    const parsed = JSON.parse(raw) as HeadlessLocalAppsConfig;
    if (parsed.enabled === false) return null;
    return { ...parsed, enabled: true };
  }

  const envFlag = env[LOCAL_APPS_ENABLED_ENV]?.trim().toLowerCase();
  if (envFlag === '1' || envFlag === 'true' || envFlag === 'yes') {
    return { enabled: true, unattended: true };
  }

  return null;
}

/**
 * Start a headless `@switch-console/local-apps` host inside `agent-controller`
 * when running standalone on a workstation or unattended GPU box.
 * Returns `null` when Console owns the broker (`SWITCH_LOCAL_APPS_MCP_FILE`)
 * or local-apps are not enabled in this controller's configuration.
 */
export async function maybeStartControllerLocalApps(options: {
  dataDir: string;
  log: Logger;
  env?: NodeJS.ProcessEnv;
  onInstancesChanged?: () => void;
  onApprovalRequired?: ConstructorParameters<typeof LocalAppsHost>[0]['onApprovalRequired'];
  getTurnContext?: ConstructorParameters<typeof LocalAppsHost>[0]['getTurnContext'];
}): Promise<ControllerLocalAppsHandle | null> {
  const env = options.env ?? process.env;
  let config: HeadlessLocalAppsConfig | null;
  try {
    config = await loadHeadlessConfig(options.dataDir, env);
  } catch (error) {
    options.log.warn('Could not load headless local-apps configuration', {
      error: errorMessage(error),
    });
    return null;
  }
  if (!config) return null;

  if (!options.onApprovalRequired) {
    options.log.warn(
      'Headless local-apps host started without a room approval handler; Ask-class tools (file_io/destructive) will be denied until wired to Switch approval requests.',
      { reviewerRole: config.reviewerRole ?? null }
    );
  }

  const runtimeDir = config.runtimeDir ?? join(options.dataDir, 'local-apps');
  const host = new LocalAppsHost({
    runtimeDir,
    artifactsDir: config.artifactsDir,
    unattended: config.unattended ?? true,
    allowedRoots: config.allowedRoots,
    onApprovalRequired: options.onApprovalRequired,
    getTurnContext: options.getTurnContext,
    onInstancesChanged: options.onInstancesChanged,
    logger: {
      info: (msg, meta) => options.log.info(msg, meta),
      warn: (msg, meta) => options.log.warn(msg, meta),
    },
  });

  await host.start();
  if (config.agents) {
    for (const [agentId, entry] of Object.entries(config.agents)) {
      if (Array.isArray(entry.apps)) {
        await host.configureAgentLocalApps(
          agentId,
          entry.apps.map((app) => ({ app }))
        );
      }
    }
  }

  return {
    host,
    config,
    getMcpServers: (agentId) => host.getManagedMcpServers(agentId),
    stop: () => host.stop(),
  };
}
