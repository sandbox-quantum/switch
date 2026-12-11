import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { homebrewOption, npmDependency } from '@switch-console/core/agents/plugins/helpers';
import { icon } from './icon';

/**
 * The Droid release Install puts on a device. Factory's install scripts take
 * no version, so the pinned install is its npm package, as Factory's guide for
 * CI does: `--include=optional` makes sure npm fetches the platform binary.
 * Update moves to npm's latest, and sessions run with Droid's own updating off.
 */
export const DROID_VERSION = '1.30.0';
export const DROID_PACKAGE = '@factory/cli';

/** Factory's scripts, which install whatever Factory released last. */
export const DROID_INSTALL_UNIX = 'curl -fsSL https://app.factory.ai/cli | sh';
export const DROID_INSTALL_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "irm https://app.factory.ai/cli/windows | iex"';

const DROID_HOST_DEPENDENCY = (() => {
  const brew = homebrewOption({ formula: 'droid', cask: true });
  const { uninstall: _uninstall, ...base } = npmDependency({
    id: 'droid',
    package: DROID_PACKAGE,
    binaryNames: ['droid'],
    installFlags: '--include=optional',
    version: DROID_VERSION,
    versionEnv: { FACTORY_DROID_AUTO_UPDATE_ENABLED: 'false' },
    linuxUserPrefix: true,
    installDocs: 'https://docs.factory.com/cli/getting-started/quickstart',
    extraOptions: {
      macos: [
        { method: 'curl', command: DROID_INSTALL_UNIX, installedAt: ['.local/bin/droid'] },
        brew,
      ],
      linux: [{ method: 'curl', command: DROID_INSTALL_UNIX, installedAt: ['.local/bin/droid'] }],
      windows: [{ method: 'powershell', command: DROID_INSTALL_WINDOWS }],
    },
  });
  // Uninstall stays unoffered, as for Factory's scripts, which have no
  // uninstaller. `droid update` updates an installation Switch cannot place;
  // the npm one updates through npm, as Droid itself asks.
  return {
    ...base,
    updates: {
      kind: 'supported' as const,
      releaseSource: { kind: 'npm' as const, package: DROID_PACKAGE },
      update: { kind: 'cli' as const, args: ['update'] },
    },
  };
})();

export const plugin = definePlugin(
  {
    id: 'droid',
    name: 'Factory Droid',
    description:
      "Factory's Droid agent CLI over ACP, with its autonomy levels mapped to Switch's runtime modes.",
    websiteUrl: 'https://docs.factory.com',
    cliLabel: 'Droid CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: DROID_HOST_DEPENDENCY,
    mcp: {
      kind: 'none',
    },
    models: {
      kind: 'none',
    },
    plugins: {
      kind: 'none',
    },
    prompt: {
      kind: 'none',
    },
    sessions: {
      kind: 'resumable',
    },
    repoAgents: { kind: 'none' },
  },
  { icon }
);

export function droidUpdateCommand(binaryPath: string): { command: string; args: string[] } {
  return { command: binaryPath, args: ['update'] };
}

export const provider = registerPluginBehavior(plugin, {
  hostDependency: { buildUpdateCommand: droidUpdateCommand },
  prompt: {
    buildCommand: () => {
      throw new Error('Factory Droid runs through the ACP session host.');
    },
  },
});
