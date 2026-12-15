import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { npmDependency } from '@switch-console/core/agents/plugins/helpers';
import { icon } from './icon';

/**
 * The Cline CLI release Install puts on a device: an exact 3.x, since the npm
 * name `cline` once belonged to an unrelated package. Update moves to npm's
 * latest, and sessions run with Cline's own updating off.
 */
export const CLINE_VERSION = '3.0.76';

export const plugin = definePlugin(
  {
    id: 'cline',
    name: 'Cline',
    description:
      "Cline's open-source coding agent CLI, with approvals, model choice and resumable conversations.",
    websiteUrl: 'https://docs.cline.bot/usage/acp',
    cliLabel: 'Cline CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: npmDependency({
      id: 'cline',
      package: 'cline',
      version: CLINE_VERSION,
      // `cline --version` also sends Cline's telemetry and waits for it, which
      // takes 10 s per DNS lookup that gets no answer, as on Switch Cloud,
      // where the probe timed out. With telemetry off it answers at once.
      versionEnv: { CLINE_NO_AUTO_UPDATE: '1', CLINE_TELEMETRY_DISABLED: '1' },
      linuxUserPrefix: true,
    }),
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
      throw new Error('Cline runs through the ACP session host.');
    },
  },
});
