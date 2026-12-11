import type { AgentIconAsset } from '@switch-console/core/agents/plugins';

/**
 * A plain letter mark standing in for Meta's Muse Code logo.
 */
export const icon: AgentIconAsset = {
  kind: 'svg',
  alt: 'Muse Code',
  invertInDark: true,
  variants: [
    {
      minSize: 0,
      light: `<svg width="32" height="32" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg"><title>Muse Code</title><rect x="2" y="2" width="28" height="28" rx="7" stroke="#1C1C24" stroke-width="2.5"/><path d="M9.5 23V9.5L16 17.5L22.5 9.5V23" stroke="#1C1C24" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`,
    },
  ],
};
