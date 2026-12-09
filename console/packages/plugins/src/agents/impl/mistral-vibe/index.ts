import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The Mistral Vibe release Install puts on a device. Mistral's install script
 * takes no version, so the pinned install does what the script does, with the
 * version named: uv (the release the script installs, when there is no uv),
 * the GIL build of Python 3.14, then `uv tool install` of `mistral-vibe`.
 * uv keeps a version installed this way when asked to upgrade, so Update
 * installs `@latest` instead.
 */
export const MISTRAL_VIBE_VERSION = '3.2.2';
const UV_INSTALLER = 'https://astral.sh/uv/0.11.26/install.sh';
/** Where uv puts the tool on macOS and Linux, which `vibe-acp` on the PATH links into. */
const UV_TOOL_DIR = '.local/share/uv/tools/mistral-vibe/';
// Prefixed to each uv command, not set on its own line: fish takes it only as a prefix.
const WITH_UV_PATH = 'PATH="$HOME/.local/bin:$PATH"';
const uvToolInstall = (requirement: string) =>
  `${WITH_UV_PATH} uv python install cpython-3.14 && ${WITH_UV_PATH} uv tool install --force --python cpython-3.14+gil ${requirement}`;
export const MISTRAL_VIBE_INSTALL_COMMAND = `command -v uv >/dev/null 2>&1 || curl -LsSf ${UV_INSTALLER} | sh && ${uvToolInstall(`mistral-vibe==${MISTRAL_VIBE_VERSION}`)}`;
export const MISTRAL_VIBE_UPDATE_COMMAND = uvToolInstall('mistral-vibe@latest');

/**
 * Re-reads PATH from the registry into the running PowerShell, so a `uv` the line before
 * just installed can be called without opening a new terminal. No `$` or `%`, so it
 * survives cmd.exe and PowerShell alike.
 */
const REFRESH_PATH =
  "[Environment]::SetEnvironmentVariable('Path', " +
  "[Environment]::GetEnvironmentVariable('Path', 'User') + ';' + " +
  "[Environment]::GetEnvironmentVariable('Path', 'Machine'), 'Process')";

/**
 * Mistral's documented Windows install (https://github.com/mistralai/mistral-vibe#get-started):
 * install uv with `irm https://astral.sh/uv/install.ps1 | iex`, then
 * `uv tool install mistral-vibe` in a new terminal. Done here in one PowerShell, refreshing
 * PATH in between instead of opening a new terminal.
 */
export const MISTRAL_VIBE_INSTALL_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "' +
  `irm https://astral.sh/uv/install.ps1 | iex; ${REFRESH_PATH}; uv tool install mistral-vibe==${MISTRAL_VIBE_VERSION}"`;

/**
 * `uv tool install` leaves an installed tool alone, and `uv tool upgrade` keeps
 * the pinned version, so updates reinstall the latest.
 */
export const MISTRAL_VIBE_UPDATE_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "' +
  `${REFRESH_PATH}; uv tool install --force mistral-vibe@latest"`;

export const plugin = definePlugin(
  {
    id: 'mistral-vibe',
    name: 'Mistral Vibe',
    description:
      "Mistral's coding agent CLI over ACP, with approvals, model choice and resumable conversations.",
    websiteUrl: 'https://github.com/mistralai/mistral-vibe',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'mistral-vibe',
      binaryNames: ['vibe-acp'],
      versionEnv: { VIBE_ENABLE_UPDATE_CHECKS: 'false', VIBE_ENABLE_AUTO_UPDATE: 'false' },
      installCommands: {
        macos: [
          {
            method: 'curl',
            command: MISTRAL_VIBE_INSTALL_COMMAND,
            updateCommand: MISTRAL_VIBE_UPDATE_COMMAND,
            installedAt: [UV_TOOL_DIR],
          },
        ],
        linux: [
          {
            method: 'curl',
            command: MISTRAL_VIBE_INSTALL_COMMAND,
            updateCommand: MISTRAL_VIBE_UPDATE_COMMAND,
            installedAt: [UV_TOOL_DIR],
          },
        ],
        windows: [
          {
            method: 'powershell',
            command: MISTRAL_VIBE_INSTALL_WINDOWS,
            updateCommand: MISTRAL_VIBE_UPDATE_WINDOWS,
          },
        ],
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'github',
          repo: 'mistralai/mistral-vibe',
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
      throw new Error('Mistral Vibe runs through the ACP session host.');
    },
  },
});
