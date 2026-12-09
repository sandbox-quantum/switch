import type { AgentIconAsset } from '@switch-console/core/agents/plugins';

/**
 * A plain letter mark standing in for Hermes Agent's logo, whose use outside
 * Nous Research's own materials no licence covers.
 */
export const icon: AgentIconAsset = {
  kind: 'svg',
  alt: 'Hermes Agent',
  invertInDark: true,
  variants: [
    {
      minSize: 0,
      light: `<svg width="32" height="32" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg"><title>Hermes Agent</title><rect x="2" y="2" width="28" height="28" rx="7" stroke="#1C1C24" stroke-width="2.5"/><path d="M11 9V23M21 9V23M11 16H21" stroke="#1C1C24" stroke-width="3" stroke-linecap="round"/></svg>`,
    },
  ],
};
