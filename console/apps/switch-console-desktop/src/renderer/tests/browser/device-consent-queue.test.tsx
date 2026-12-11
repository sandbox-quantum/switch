import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import type {
  DeviceConsentAsk,
  DeviceConsentEvent,
} from '@shared/core/embedded-controller/embedded-controller';

const rpc = vi.hoisted(() => ({
  embeddedController: {
    allowForAgent: vi.fn(async () => {}),
    denyForAgent: vi.fn(async () => {}),
    consentAsks: vi.fn(async (): Promise<DeviceConsentEvent[]> => []),
  },
}));
vi.mock('@renderer/lib/ipc', () => ({
  rpc,
  events: { on: () => () => {} },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { serverById: () => ({ name: 'Acme', url: 'https://switch.example.com' }) },
}));

const { ModalRenderer } = await import('@renderer/lib/modal/modal-renderer');
const { modalStore } = await import('@renderer/lib/modal/modal-store');
const { DeviceConsentPrompts } = await import('@renderer/features/machines/device-consent-prompts');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SCOUT: DeviceConsentAsk = {
  agentId: 'agent-1',
  name: 'scout',
  displayName: null,
  bypass: true,
  directory: null,
};
const RANGER: DeviceConsentAsk = { ...SCOUT, agentId: 'agent-2', name: 'ranger' };

let host: HTMLDivElement | null = null;
let root: Root | null = null;

afterEach(async () => {
  await act(async () => root?.unmount());
  host?.remove();
  host = null;
  root = null;
  modalStore.closeModal();
});

const settle = async () => {
  for (let i = 0; i < 5; i++) await act(async () => new Promise((r) => setTimeout(r, 0)));
};

const title = () => document.querySelector('[data-slot="dialog-title"]')?.textContent ?? '';

function button(text: string): HTMLButtonElement {
  const found = [...document.querySelectorAll('button')].find((b) => b.textContent === text);
  if (!found) throw new Error(`No button "${text}" in: ${document.body.textContent}`);
  return found;
}

// CHOO-4818: two agents asking at once get one dialog each, one after the
// other. The host keeps a closing dialog mounted for its exit animation, so
// the second ask used to open in the first one's component, still showing
// "Allowing…" with every button disabled.
it('opens the second of two queued asks ready to answer, after allowing the first', async () => {
  rpc.embeddedController.consentAsks.mockResolvedValueOnce([
    { serverId: 'srv', asks: [SCOUT, RANGER] },
  ]);
  host = document.createElement('div');
  document.body.appendChild(host);
  root = createRoot(host);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <ModalRenderer />
        <DeviceConsentPrompts />
      </QueryClientProvider>
    )
  );
  await settle();

  expect(title()).toContain('Allow scout');
  await act(async () => button('Allow').click());
  await settle();
  expect(rpc.embeddedController.allowForAgent).toHaveBeenCalledWith(
    expect.objectContaining({ agentId: 'agent-1' })
  );

  expect(title()).toContain('Allow ranger');
  for (const text of ['Allow', 'Don’t allow', 'Decide later'])
    expect(button(text).disabled, text).toBe(false);
  expect(document.body.textContent).not.toContain('Allowing…');

  await act(async () => button('Don’t allow').click());
  await settle();
  expect(rpc.embeddedController.denyForAgent).toHaveBeenCalledWith(
    expect.objectContaining({ agentId: 'agent-2' })
  );
  expect(rpc.embeddedController.allowForAgent).toHaveBeenCalledTimes(1);
  expect(modalStore.isOpen).toBe(false);
});
