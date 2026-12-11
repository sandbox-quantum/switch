import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import {
  buildStandardCommand,
  cursorMcpAdapter,
} from '@switch-console/core/agents/plugins/helpers';
import { grokBuildEnabled } from '@switch-console/shared';
import { icon } from './icon';

const CURSOR_INSTALL_UNIX = 'curl https://cursor.com/install -fsS | bash';
/**
 * Cursor's documented Windows install, `irm 'https://cursor.com/install?win32=true' | iex`
 * (https://cursor.com/docs/cli/installation), run through `powershell -c` so it works from
 * cmd.exe as well as PowerShell. Written without `$` or `%` for the same reason.
 */
export const CURSOR_INSTALL_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "irm \'https://cursor.com/install?win32=true\' | iex"';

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

/**
 * Cursor's CLI, or with the server's `grok_build` flag on Grok Build, which
 * Cursor became (`grokBuildEnabled`). What differs is read when it is used,
 * so a flag that turns on or off while the app runs reaches the next read.
 */
const variant = <T>(cursor: T, grokBuild: T): T => (grokBuildEnabled() ? grokBuild : cursor);

export const plugin = definePlugin(
  {
    id: 'cursor',
    get name() {
      return variant('Cursor', 'Grok Build');
    },
    get description() {
      return variant(
        "Cursor's agent CLI; provides editor-style, location-aware assistance from the shell.",
        "SpaceXAI's coding agent, formerly Cursor's agent CLI; runs Cursor's `agent` as well."
      );
    },
    get websiteUrl() {
      return variant('https://cursor.com/docs/cli/overview', 'https://docs.x.ai/build/overview');
    },
    get cliLabel() {
      return variant('Cursor CLI', 'Grok Build (formerly Cursor)');
    },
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
      get binaryNames() {
        return variant(['agent', 'cursor-agent'], ['grok', 'agent', 'cursor-agent']);
      },
      get installCommands() {
        const unix = variant(CURSOR_INSTALL_UNIX, GROK_BUILD_INSTALL_UNIX);
        return {
          macos: [{ method: 'curl' as const, command: unix }],
          linux: [{ method: 'curl' as const, command: unix }],
          windows: [
            {
              method: 'powershell' as const,
              command: variant(CURSOR_INSTALL_WINDOWS, GROK_BUILD_INSTALL_WINDOWS),
            },
          ],
        };
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'none',
        },
        // Grok Build updates itself on request (`grok update`, which Cursor's
        // `agent update` is too): re-running its install would reinstall the pin.
        get update() {
          return variant<{ kind: 'package-manager' } | { kind: 'cli'; args: string[] }>(
            { kind: 'package-manager' },
            { kind: 'cli', args: ['update'] }
          );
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
