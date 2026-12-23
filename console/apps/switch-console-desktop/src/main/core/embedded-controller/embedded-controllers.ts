import { execFile, execFileSync, spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { hostname, release } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { readDevicePolicy } from '@switch-console/agent-providers';
import { app } from 'electron';
import { listManagedAgentRecords } from '@main/core/agent-migration/managed-agents-store';
import {
  resolveAgentControllerBundlePath,
  resolveSharedHostBundlePath,
} from '@main/core/agent-runtime/impl/resolve-sidecar-bundle';
import { getAgentById } from '@main/core/agents/getAgentById';
import { featureFlagsService } from '@main/core/feature-flags/feature-flags';
import { encryptedAppSecretsStore } from '@main/core/secrets/encrypted-app-secrets-store';
import { getServer } from '@main/core/switch-servers/servers-store';
import { events } from '@main/lib/events';
import { log } from '@main/lib/logger';
import {
  embeddedControllerConsentChannel,
  embeddedControllerStateChannel,
} from '@shared/events/embeddedControllerEvents';
import {
  changeControllerPolicy,
  controllerDataDir,
  DeviceConsentDenialFile,
  EnrollmentFile,
  turnOffWatchers,
  wipeControllerIdentity,
} from './controller-files';
import { DEFAULT_BACKOFF } from './controller-supervisor';
import { EmbeddedControllerService } from './embedded-controller-service';
import { gatewayManagementPort, servesAgentSecrets } from './management-port';
import { ProviderPrecheck } from './provider-precheck';

const execute = promisify(execFile);

function base(): string {
  return join(app.getPath('userData'), 'agent-controller');
}

/** The embedded controller's data directory for a server, as the controller lays it out. */
export function embeddedControllerDataDir(serverId: string): string {
  return controllerDataDir(base(), serverId);
}

/** The controller's `--version`, run the way it will run: on Electron's binary, as Node. */
async function controllerVersion(bundle: string): Promise<string> {
  const { stdout } = await execute(process.execPath, [bundle, '--version'], {
    env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' },
    timeout: 15_000,
  });
  const version = stdout.trim();
  if (!version) throw new Error(`The agent controller at ${bundle} did not report a version.`);
  return version;
}

const controllerLog = log.child({ component: 'embedded-agent-controller' });

/**
 * This machine, OS account and Console data folder (`root`) as the controller
 * names them (`--device-id`), so the server takes over the device this
 * Console already was here rather than adding another. Null when it cannot
 * tell, and this computer enrolls as a new device, as it always did; a
 * controller that fails to say is logged.
 */
async function controllerDeviceId(bundle: string, root: string): Promise<string | null> {
  try {
    const { stdout } = await execute(
      process.execPath,
      [bundle, '--device-id', '--device-root', root],
      {
        env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' },
        timeout: 15_000,
      }
    );
    const id = stdout.trim();
    if (/^[0-9a-f]{64}$/.test(id)) return id;
    if (id)
      controllerLog.warn('The agent controller named this computer oddly; enrolling without it');
    return null;
  } catch (error) {
    controllerLog.warn('Could not ask the agent controller which computer this is', {
      error: error instanceof Error ? error.message : String(error),
    });
    return null;
  }
}

/**
 * The name people know this computer by: on a Mac the computer name from its
 * Sharing settings, which the host name often is not; elsewhere the host name.
 */
function computerName(): string {
  if (process.platform !== 'darwin') return hostname();
  try {
    const name = execFileSync('scutil', ['--get', 'ComputerName'], {
      encoding: 'utf8',
      timeout: 2000,
    }).trim();
    if (name) return name;
    controllerLog.warn('This Mac has no computer name; using its host name');
  } catch (error) {
    controllerLog.warn('Could not read this Mac’s computer name; using its host name', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
  return hostname();
}

/** Started as onboarding opens; see {@link ProviderPrecheck}. */
export const providerPrecheck = new ProviderPrecheck({
  execPath: process.execPath,
  bundles: {
    controller: resolveAgentControllerBundlePath,
    sharedHost: resolveSharedHostBundlePath,
  },
  env: () => process.env,
  seedFile: () => join(base(), 'provider-precheck.json'),
  probeDir: () => join(base(), 'provider-precheck'),
  execute: async (executable, args, env) => {
    // Every provider's check allows itself well under this; it is a backstop.
    await execute(executable, args, { env, timeout: 120_000, windowsHide: true });
  },
  log: {
    warn: (message, fields) => log.warn(message, { event: 'embedded_controller', ...fields }),
  },
  read: async (file) => {
    try {
      return await readFile(file, 'utf8');
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
      throw error;
    }
  },
  now: Date.now,
});

export const embeddedControllerService = new EmbeddedControllerService({
  platform: process.platform,
  machine: () => ({
    name: computerName(),
    hostname: hostname(),
    platform: {
      os:
        process.platform === 'darwin'
          ? 'macos'
          : process.platform === 'win32'
            ? 'windows'
            : process.platform,
      arch: process.arch,
      os_version: release(),
    },
  }),
  records: new EnrollmentFile(() => join(base(), 'state.json')),
  serverApiUrl: async (serverId) => (await getServer(serverId))?.url ?? null,
  secrets: encryptedAppSecretsStore,
  management: gatewayManagementPort,
  files: {
    dataDir: (serverId) => controllerDataDir(base(), serverId),
    turnOffWatchers,
    wipeIdentity: wipeControllerIdentity,
    readPolicy: readDevicePolicy,
    changePolicy: changeControllerPolicy,
  },
  bundles: {
    controller: resolveAgentControllerBundlePath,
    sharedHost: resolveSharedHostBundlePath,
  },
  controllerVersion,
  controllerDeviceId,
  // This Console's own data folder: one device per Console, wherever its
  // per-server controller data lives inside it.
  deviceRoot: () => app.getPath('userData'),
  spawn: (command, args, options) => spawn(command, args, options),
  execPath: process.execPath,
  env: () => process.env,
  emit: (event) => events.emit(embeddedControllerStateChannel, event),
  emitConsent: (event) => events.emit(embeddedControllerConsentChannel, event),
  denials: new DeviceConsentDenialFile(() => join(base(), 'device-consent-denials.json')),
  log: {
    info: (message, fields) => log.info(message, { event: 'embedded_controller', ...fields }),
    warn: (message, fields) => log.warn(message, { event: 'embedded_controller', ...fields }),
    error: (message, fields) => log.error(message, { event: 'embedded_controller', ...fields }),
  },
  controllerLine: (serverId, level, line) => controllerLog[level](line, { serverId }),
  now: Date.now,
  backoff: DEFAULT_BACKOFF,
  revokeGraceMs: 20_000,
  stopTimeoutMs: 4_000,
  movedAgents: async (serverId) => {
    const names: string[] = [];
    for (const record of await listManagedAgentRecords()) {
      if (record.placement.kind !== 'this-computer' || record.placement.serverId !== serverId)
        continue;
      names.push((await getAgentById(record.agentId))?.name ?? record.agentId);
    }
    return names;
  },
  providerSeed: () => providerPrecheck.seedFile(),
  sealsGivenLogins: async (serverId) => {
    const server = await getServer(serverId);
    if (!server) return false;
    const { flags } = await featureFlagsService.current(server);
    if (flags.additional_agent_providers) return true;
    return flags.agent_secrets && servesAgentSecrets(server);
  },
  localAppsEnabled: async (serverId) => {
    const server = await getServer(serverId);
    if (!server) return false;
    return (await featureFlagsService.current(server)).flags.local_apps;
  },
});
