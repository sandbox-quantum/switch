import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * Nous Research's source installer. Without a terminal it would skip the
 * setup stages anyway; `--no-gateway-service` also leaves out the background
 * service it offers to install at login, which Switch does not need: `hermes
 * acp` starts Hermes' gateway when a session needs it.
 */
export const HERMES_INSTALL_COMMAND =
  'curl -fsSL https://hermesagent.com/install.sh | bash -s -- --non-interactive --no-gateway-service';
export const HERMES_INSTALL_COMMAND_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "& ([scriptblock]::Create((irm https://hermesagent.com/install.ps1))) -NonInteractive -NoGatewayService"';

export const plugin = definePlugin(
  {
    id: 'hermes',
    name: 'Hermes Agent',
    shortName: 'Hermes',
    description:
      "Nous Research's open-source agent, run through its CLI over ACP with approvals, model choice and saved conversations.",
    websiteUrl: 'https://hermesagent.com/docs/user-guide/features/acp',
    cliLabel: 'Hermes CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'hermes',
      binaryNames: ['hermes'],
      installCommands: {
        macos: [{ method: 'curl', command: HERMES_INSTALL_COMMAND, recommended: true }],
        linux: [{ method: 'curl', command: HERMES_INSTALL_COMMAND, recommended: true }],
        windows: [
          { method: 'powershell', command: HERMES_INSTALL_COMMAND_WINDOWS, recommended: true },
        ],
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'none',
        },
        // `--yes` takes the config-migration prompts an update can ask, which
        // would otherwise wait on a terminal nobody has.
        update: {
          kind: 'cli',
          args: ['update', '--yes'],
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
      throw new Error('Hermes runs through the ACP session host.');
    },
  },
});
