import type { CLIAgentPluginProvider } from '@switch-console/core/agents/plugins';
import type {
  DependencyDescriptor,
  DependencyStatus,
  ProbeResult,
} from '@switch-console/core/deps/runtime';
import { pluginRegistry } from '@switch-console/plugins/agents';

/**
 * Agents that output their version on stderr, time out during probing, or return
 * a non-zero exit code are still "available" if a path was resolved or any output
 * was produced. This mirrors the logic in ConnectionsService.resolveStatus().
 */
function agentResolveStatus(result: ProbeResult): DependencyStatus {
  if (result.path !== null) return 'available';
  if (result.timedOut && result.stdout) return 'available';
  if (result.exitCode !== null && (result.stdout || result.stderr)) return 'available';
  return result.exitCode === null ? 'missing' : 'error';
}

/**
 * Maps a single plugin provider to the runtime DependencyDescriptor consumed by
 * HostDependencyManager. The explicit return type ensures all capability fields
 * that need mapping are visible in one place — omitting a field here is a
 * reviewable gap rather than a silent runtime bug.
 */
export function buildDescriptorFromProvider(
  provider: CLIAgentPluginProvider
): DependencyDescriptor {
  const { metadata, capabilities, behavior } = provider;
  const hostDep = capabilities.hostDependency;

  const commandHooks = behavior.hostDependency
    ? {
        resolveLatestVersion: behavior.hostDependency.resolveLatestVersion?.bind(
          behavior.hostDependency
        ),
        buildUpdateCommand: behavior.hostDependency.buildUpdateCommand?.bind(
          behavior.hostDependency
        ),
        buildUninstallCommand: behavior.hostDependency.buildUninstallCommand?.bind(
          behavior.hostDependency
        ),
      }
    : undefined;

  // What a plugin may change while the app runs (the `cursor` provider's,
  // which follow the server's `grok_build` flag) is read from it when used.
  return {
    id: metadata.id,
    get name() {
      return metadata.name;
    },
    category: 'agent',
    get commands() {
      const binaryNames = hostDep.binaryNames;
      return binaryNames.length > 0 ? binaryNames : [metadata.id];
    },
    skipVersionProbe: hostDep.skipVersionProbe,
    versionArgs: hostDep.versionArgs,
    versionEnv: hostDep.versionEnv,
    get docUrl() {
      return metadata.websiteUrl;
    },
    resolveStatus: behavior.hostDependency?.resolveStatus
      ? behavior.hostDependency.resolveStatus.bind(behavior.hostDependency)
      : agentResolveStatus,
    get updates() {
      return hostDep.updates;
    },
    get installCommands() {
      return hostDep.installCommands;
    },
    uninstall: hostDep.uninstall,
    commandHooks,
  };
}

function buildAgentDependencies(): DependencyDescriptor[] {
  return pluginRegistry.getAll().map(buildDescriptorFromProvider);
}

export const DEPENDENCIES: DependencyDescriptor[] = buildAgentDependencies();

export function getDependencyDescriptor(id: string): DependencyDescriptor | undefined {
  return DEPENDENCIES.find((d) => d.id === id);
}
