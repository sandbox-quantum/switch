import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The release Switch installs, Hermes v1.0.0 (2026-12-08): the commit its
 * `v1.0.0` tag points to, since the installer pins a commit rather than a tag.
 * Move it with the pin in agent-providers' `scripts/install-pinned-cli.sh`
 * and the box image's `HERMES_COMMIT` (with its installer's checksum), which
 * a test holds to this.
 */
export const HERMES_COMMIT = '2e0157dd930767521e3f9ed1a7f61a7b59a0576d';

/**
 * Nous Research's source installer, checked out at {@link HERMES_COMMIT}.
 * Without a terminal it would skip the setup stages anyway;
 * `--no-gateway-service` also leaves out the background service it offers to
 * install at login, which Switch does not need: `hermes acp` starts Hermes'
 * gateway when a session needs it. `hermes update` later moves the checkout
 * to the latest stable release.
 */
export const HERMES_INSTALL_COMMAND = `curl -fsSL https://hermesagent.com/install.sh | bash -s -- --non-interactive --no-gateway-service --commit ${HERMES_COMMIT}`;
export const HERMES_INSTALL_COMMAND_WINDOWS = `powershell -ExecutionPolicy ByPass -c "& ([scriptblock]::Create((irm https://hermesagent.com/install.ps1))) -NonInteractive -NoGatewayService -Commit ${HERMES_COMMIT}"`;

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
      // Hermes never updates itself: `updates.check` in its config only
      // turns off the "update available" notice, so there is no
      // `versionEnv` (and no `selfUpdateOffEnv` on the runtime). But
      // `hermes --version` runs that check, a git fetch that can outlast the
      // probe's timeout; `hermes acp --version` prints the same version
      // without it.
      versionArgs: ['acp', '--version'],
      // Hermes refuses to start without its environment, found under
      // HERMES_HOME or else ~/.hermes, which the probe's own home would hide.
      versionHomeEnv: { HERMES_HOME: '.hermes' },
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
          kind: 'github',
          repo: 'NousResearch/hermes-agent',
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
