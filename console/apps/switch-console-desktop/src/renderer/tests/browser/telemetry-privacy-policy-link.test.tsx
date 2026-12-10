import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import TelemetrySettingsCard from '@renderer/features/settings/components/TelemetrySettingsCard';
import { TelemetryConsentDialog } from '@renderer/features/telemetry/TelemetryConsentDialog';

/**
 * The usage-data dialog and the Preferences card link the Switch privacy
 * policy beside "Read what is collected": the policy covers this app and the
 * usage data it shares.
 */

const openExternalUrl = vi.hoisted(() => vi.fn());
vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl }));

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => openExternalUrl.mockReset());

afterEach(() => {
  act(() => root?.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(node: ReactNode) {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(<QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);
  });
}

function button(name: string): HTMLButtonElement {
  const match = [...document.querySelectorAll('button')].find(
    (el) => el.textContent?.trim() === name
  );
  if (match === undefined) throw new Error(`no "${name}" button`);
  return match;
}

describe('privacy policy link beside the usage-data details', () => {
  for (const [where, node] of [
    ['usage-data dialog', <TelemetryConsentDialog key="dialog" onAnswered={() => {}} />],
    ['Preferences card', <TelemetrySettingsCard key="card" />],
  ] as const) {
    it(`opens the Switch privacy policy from the ${where}`, async () => {
      await render(node);

      await act(async () => button('Privacy Policy').click());

      expect(openExternalUrl).toHaveBeenCalledWith(
        'https://docs.switchagents.ai/legal/privacy-policy',
        'Could not open the privacy policy'
      );
      expect(button('Read what is collected')).toBeTruthy();
    });
  }
});
