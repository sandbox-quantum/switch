import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The Goose release Install puts on a device, fetched with that release's own
 * script and named to it in `GOOSE_VERSION`. Update runs the script of the
 * moving `stable` release, which installs the latest.
 */
export const GOOSE_VERSION = '1.62.0';

// CONFIGURE=false keeps the script from starting `goose configure`, which asks
// questions on the terminal; the person runs it as the sign-in command instead.
export const GOOSE_INSTALL_COMMAND = `curl -fsSL https://github.com/aaif-goose/goose/releases/download/v${GOOSE_VERSION}/download_cli.sh | GOOSE_VERSION=v${GOOSE_VERSION} CONFIGURE=false bash`;
export const GOOSE_UPDATE_COMMAND =
  'curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | CONFIGURE=false bash';

/**
 * Goose's documented Windows install is its `download_cli.ps1`
 * (https://goose-docs.ai/docs/getting-started/installation), which the release does not
 * host, so it is fetched from the repository as the docs do. The script reads
 * `CONFIGURE=false` from the environment like the shell one; it is set with
 * `[Environment]::SetEnvironmentVariable` rather than `$env:CONFIGURE`, so the command has no
 * `$` or `%` and runs from cmd.exe as well as PowerShell.
 */
const gooseWindows = (version: string) =>
  'powershell -ExecutionPolicy ByPass -c "' +
  "[Environment]::SetEnvironmentVariable('CONFIGURE', 'false', 'Process'); " +
  (version
    ? `[Environment]::SetEnvironmentVariable('GOOSE_VERSION', '${version}', 'Process'); `
    : '') +
  'irm https://raw.githubusercontent.com/aaif-goose/goose/main/download_cli.ps1 | iex"';
export const GOOSE_INSTALL_WINDOWS = gooseWindows(`v${GOOSE_VERSION}`);
export const GOOSE_UPDATE_WINDOWS = gooseWindows('');

export const plugin = definePlugin(
  {
    id: 'goose',
    name: 'Goose',
    description:
      'Block’s open-source Goose agent over ACP, on the model provider you configure for it.',
    websiteUrl: 'https://goose-docs.ai/docs/guides/acp-clients',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'goose',
      binaryNames: ['goose'],
      installCommands: {
        macos: [
          {
            method: 'curl',
            command: GOOSE_INSTALL_COMMAND,
            updateCommand: GOOSE_UPDATE_COMMAND,
            installedAt: ['.local/bin/goose'],
          },
        ],
        linux: [
          {
            method: 'curl',
            command: GOOSE_INSTALL_COMMAND,
            updateCommand: GOOSE_UPDATE_COMMAND,
            installedAt: ['.local/bin/goose'],
          },
        ],
        windows: [
          {
            method: 'powershell',
            command: GOOSE_INSTALL_WINDOWS,
            updateCommand: GOOSE_UPDATE_WINDOWS,
            installedAt: ['.local\\bin\\goose.exe'],
          },
        ],
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'github',
          repo: 'aaif-goose/goose',
        },
        update: {
          kind: 'package-manager',
        },
      },
    },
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

export const provider = registerPluginBehavior(plugin, {
  prompt: {
    buildCommand: () => {
      throw new Error('Goose runs through the ACP session host.');
    },
  },
});
