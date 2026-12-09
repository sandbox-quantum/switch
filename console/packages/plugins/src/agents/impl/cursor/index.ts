import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import {
  buildStandardCommand,
  cursorMcpAdapter,
} from '@switch-console/core/agents/plugins/helpers';
import { icon } from './icon';

/**
 * The Grok Build release Switch was tested with. Its installers take a version
 * (the vendor publishes no checksum), so a new install gets this one, and
 * Update (`grok update`) moves past it. The provider turns the CLI's own
 * background self-update off (`GROK_DISABLE_AUTOUPDATER`) for every process.
 */
export const GROK_BUILD_VERSION = '1.0.106';
/**
 * Grok Build's documented install (https://github.com/xai-org/grok-build),
 * pinned: its own installer puts `grok` (and `agent`, the name Cursor's CLI
 * had) in `~/.grok/bin` and adds that folder to the shell's PATH. Cursor became
 * Grok Build on 2026-11-30; the provider keeps the id `cursor`.
 */
export const GROK_BUILD_INSTALL_UNIX = `curl -fsSL https://x.ai/cli/install.sh | bash -s ${GROK_BUILD_VERSION}`;
/**
 * Its Windows install, `irm https://x.ai/cli/install.ps1 | iex`, run through
 * `powershell -c` so it works from cmd.exe as well as PowerShell, pinned with
 * the `GROK_VERSION` the installer reads. Written without `$` or `%` for the
 * same reason.
 */
export const GROK_BUILD_INSTALL_WINDOWS = `powershell -ExecutionPolicy ByPass -c "[Environment]::SetEnvironmentVariable('GROK_VERSION', '${GROK_BUILD_VERSION}', 'Process'); irm https://x.ai/cli/install.ps1 | iex"`;

export const plugin = definePlugin(
  {
    id: 'cursor',
    name: 'Grok Build',
    description:
      "SpaceXAI's coding agent, formerly Cursor's agent CLI; runs Cursor's `agent` as well.",
    websiteUrl: 'https://docs.x.ai/build/overview',
    cliLabel: 'Grok Build (formerly Cursor)',
    supportsAutoMode: false,
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'cursor',
      binaryNames: ['grok', 'agent', 'cursor-agent'],
      installCommands: {
        macos: [
          {
            method: 'curl',
            command: GROK_BUILD_INSTALL_UNIX,
          },
        ],
        linux: [
          {
            method: 'curl',
            command: GROK_BUILD_INSTALL_UNIX,
          },
        ],
        windows: [
          {
            method: 'powershell',
            command: GROK_BUILD_INSTALL_WINDOWS,
          },
        ],
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'none',
        },
        // Both CLIs update themselves on request: `grok update`, and
        // Cursor's `agent update`. Re-running the install would reinstall the pin.
        update: {
          kind: 'cli',
          args: ['update'],
        },
      },
    },
    mcp: {
      kind: 'supported',
      scope: 'global',
      supportedTransports: ['stdio', 'http'],
    },
    models: {
      kind: 'none',
    },
    plugins: {
      kind: 'none',
    },
    prompt: {
      kind: 'argv',
      flag: '',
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
    buildCommand: (ctx) =>
      buildStandardCommand(ctx, {
        autoApproveFlag: '-f --approve-mcps',
        initialPromptFlag: '',
        resumeFlag: '--resume',
      }),
  },
  mcp: {
    ...cursorMcpAdapter(),
    // Read at session start, and only the model and the instructions.
    launchProfileSettings: () => ({}),
  },
});
