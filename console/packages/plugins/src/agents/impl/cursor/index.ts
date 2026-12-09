import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import {
  buildStandardCommand,
  cursorMcpAdapter,
} from '@switch-console/core/agents/plugins/helpers';
import { icon } from './icon';

/**
 * Grok Build's documented install (https://github.com/xai-org/grok-build): its
 * own installer puts `grok` (and `agent`, the name Cursor's CLI had) in
 * `~/.grok/bin` and adds that folder to the shell's PATH. Cursor became Grok
 * Build on 2026-11-30; the provider keeps the id `cursor`.
 */
const GROK_BUILD_INSTALL_UNIX = 'curl -fsSL https://x.ai/cli/install.sh | bash';
/**
 * Its Windows install, `irm https://x.ai/cli/install.ps1 | iex`, run through
 * `powershell -c` so it works from cmd.exe as well as PowerShell. Written
 * without `$` or `%` for the same reason.
 */
export const GROK_BUILD_INSTALL_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "irm https://x.ai/cli/install.ps1 | iex"';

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
        update: {
          kind: 'package-manager',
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
