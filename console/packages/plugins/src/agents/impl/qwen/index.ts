import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { homebrewOption, npmDependency } from '@switch-console/core/agents/plugins/helpers';
import { icon } from './icon';

/**
 * The Qwen Code release Install puts on a device. Update moves to npm's
 * latest, and sessions run with Qwen's own update check off.
 */
export const QWEN_VERSION = '0.29.7';

/**
 * Qwen Code from npm or Homebrew, as its README offers. On Linux npm installs
 * into the user prefix (`linuxUserPrefix`). Homebrew installs its own latest.
 */
const QWEN_HOST_DEPENDENCY = (() => {
  const brew = homebrewOption({ formula: 'qwen-code' });
  return npmDependency({
    id: 'qwen',
    package: '@qwen-code/qwen-code',
    version: QWEN_VERSION,
    versionEnv: { QWEN_CODE_SKIP_UPDATE_CHECK_ONCE: 'true' },
    linuxUserPrefix: true,
    extraOptions: { macos: [brew], linux: [brew] },
  });
})();

export const plugin = definePlugin(
  {
    id: 'qwen',
    name: 'Qwen Code',
    description:
      "Alibaba's open-source coding agent over ACP, with approvals, questions and persistent conversations.",
    websiteUrl: 'https://qwenlm.github.io/qwen-code-docs/',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: QWEN_HOST_DEPENDENCY,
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
      throw new Error('Qwen Code runs through the ACP session host.');
    },
  },
});
