import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { npmDependency } from '@switch-console/core/agents/plugins/helpers';
import { icon } from './icon';

/**
 * The Pi release Install puts on a device. Update moves to npm's latest. On
 * Linux it installs into the user prefix, as OpenCode does (`linuxUserPrefix`).
 * Its packages' install scripts are not run: Pi needs none of them.
 */
export const PI_VERSION = '1.8.0';

const PI_HOST_DEPENDENCY = npmDependency({
  id: 'pi',
  package: '@earendil-works/pi-coding-agent',
  version: PI_VERSION,
  installFlags: '--ignore-scripts',
  versionEnv: { PI_SKIP_VERSION_CHECK: '1' },
  linuxUserPrefix: true,
});

export const plugin = definePlugin(
  {
    id: 'pi',
    name: 'Pi',
    description:
      'Minimal, extensible open-source coding agent that runs on the model provider you sign it in to.',
    websiteUrl: 'https://pi.dev',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: PI_HOST_DEPENDENCY,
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
      throw new Error('Pi runs through the session host, over its RPC mode.');
    },
  },
});
