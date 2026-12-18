import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The Muse Code release tested with Switch and installed in Switch Cloud boxes
 * (`deploy/hosted/box/image/Dockerfile`).
 */
export const MUSE_VERSION = '1.4.28-R10562.1';

export const MUSE_INSTALL_COMMAND =
  'MUSE_NO_AUTO_UPDATE=1 curl -fsSL https://dev.meta.ai/install.sh | bash';

export const MUSE_INSTALL_COMMAND_WINDOWS =
  "powershell -ExecutionPolicy ByPass -c \"[Environment]::SetEnvironmentVariable('MUSE_NO_AUTO_UPDATE', '1', 'Process'); irm https://dev.meta.ai/install.ps1 | iex\"";

export const plugin = definePlugin(
  {
    id: 'muse',
    name: 'Muse Code',
    shortName: 'Muse',
    description:
      "Meta's terminal coding agent powered by Muse Spark over MSP (Muse Session Protocol), with approvals, reasoning effort, model switching and resumable sessions.",
    websiteUrl: 'https://dev.meta.ai',
    cliLabel: 'Muse CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'muse',
      binaryNames: ['muse'],
      versionEnv: { MUSE_NO_AUTO_UPDATE: '1' },
      installCommands: {
        macos: [{ method: 'curl', command: MUSE_INSTALL_COMMAND, recommended: true }],
        linux: [{ method: 'curl', command: MUSE_INSTALL_COMMAND, recommended: true }],
        windows: [
          { method: 'powershell', command: MUSE_INSTALL_COMMAND_WINDOWS, recommended: true },
        ],
      },
      updates: {
        kind: 'none',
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
      throw new Error('Muse Code runs through the MSP session host.');
    },
  },
  mcp: {
    // Muse takes its MCP servers over the MSP session host, not a config
    // file, so there is no file for these to read or write.
    readServers: async () => [],
    writeServers: async () => {},
    removeServer: async () => {},
    // Read at session start, and only the model and the instructions.
    launchProfileSettings: () => ({}),
  },
});
