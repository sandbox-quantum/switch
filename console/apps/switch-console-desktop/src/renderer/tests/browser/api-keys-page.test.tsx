/**
 * Settings → API keys as Console draws it: the registration keys with the
 * form that makes one and the key just made, and the agents' own keys, each
 * copied through the main process and a registration key deleted after a
 * second click. Each case saves a screenshot under the app's gitignored
 * `build/acceptance/api-keys/`.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';
import type { SwitchApiKey } from '@shared/core/switch-servers/switch-servers';

const calls = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  reveal: vi.fn(),
  remove: vi.fn(),
  toastError: vi.fn(),
}));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    switchServers: {
      listMyApiKeys: calls.list,
      createRegistrationKey: calls.create,
      revealApiKey: calls.reveal,
      deleteApiKey: calls.remove,
    },
  },
}));
vi.mock('sonner', () => ({ toast: { error: calls.toastError } }));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    activeServer: { id: 'server', name: 'Acme' },
    statusFor: () => ({ connected: true, user: { id: 'ada', name: 'Ada Lovelace' } }),
  },
}));

import '@renderer/index.css';
import { ApiKeysSettingsPage } from '@renderer/features/settings/pages/api-keys-page';
import { ThemeContext } from '@renderer/lib/providers/theme-provider';

const SHOTS = '../../../../build/acceptance/api-keys';

function key(patch: Partial<SwitchApiKey> & { id: string; label: string }): SwitchApiKey {
  return {
    type: 'registration',
    keyPrefix: 'sk_3f9a1c',
    createdAt: '2026-11-03T10:00:00Z',
    expiresAt: '2027-02-01T10:00:00Z',
    ...patch,
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(async () => {
  await page.viewport(1100, 1200);
  for (const call of Object.values(calls)) call.mockReset();
  calls.list.mockResolvedValue([
    key({ id: 'ci', label: 'CI runner' }),
    key({
      id: 'old',
      label: 'Old laptop',
      expiresAt: '2026-10-01T10:00:00Z',
      keyPrefix: 'sk_77b0e2',
    }),
    key({ id: 'boot', label: 'First setup', type: 'bootstrap', expiresAt: null }),
    key({ id: 'agent', label: 'reviewer', type: 'agent', expiresAt: null, keyPrefix: 'sk_a1d4c8' }),
    key({ id: 'retired', label: 'Gone', type: 'retired' }),
  ]);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLDivElement> {
  container = document.createElement('div');
  container.style.width = '960px';
  container.style.padding = '24px';
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () =>
    root!.render(
      <ThemeContext.Provider
        value={{
          theme: 'emlight',
          effectiveTheme: 'emlight',
          setTheme: () => {},
          toggleTheme: () => {},
        }}
      >
        <QueryClientProvider client={client}>
          <ApiKeysSettingsPage />
        </QueryClientProvider>
      </ThemeContext.Provider>
    )
  );
  await vi.waitFor(() => expect(container!.textContent).toContain('CI runner'));
  return container;
}

async function shot(el: HTMLElement, name: string): Promise<void> {
  for (const node of el.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/${name}.png`, element: el });
}

function button(el: HTMLElement, label: string): HTMLButtonElement | undefined {
  return [...el.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.getAttribute('aria-label') === label || b.textContent?.trim() === label
  );
}

it('lists your registration keys and your agents’ keys, leaving out any other', async () => {
  const el = await render();
  expect(el.textContent).toContain('Manage registration tokens for connecting agents to Acme.');
  expect(el.textContent).toContain('Registration keys');
  expect(el.textContent).toContain('Agent keys');
  expect(el.textContent).toContain('Each of your agents signs in with its own key.');
  expect(el.textContent).toContain('Expired 2026-10-01');
  expect(el.textContent).toContain('No expiry');
  expect(el.textContent).toContain('2026-11-03');
  expect(el.textContent).not.toContain('Gone');
  expect(button(el, 'Delete CI runner')).toBeDefined();
  expect(button(el, 'Delete First setup')).toBeUndefined();
  expect(button(el, 'Delete reviewer')).toBeUndefined();
  expect(button(el, 'Copy reviewer')).toBeDefined();
  await shot(el, 'api-keys');
});

it('makes a registration key and shows it once, in full, to copy', async () => {
  calls.create.mockResolvedValue({
    id: 'new',
    label: 'Build box',
    key: 'example-key-shown-once',
    createdAt: '2026-11-30T10:00:00Z',
    expiresAt: '2027-02-28T10:00:00Z',
  });
  const el = await render();
  const input = el.querySelector<HTMLInputElement>('input[aria-label="New key\'s label"]')!;
  await act(async () => {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    set.call(input, 'Build box');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => button(el, 'Never')!.click());
  expect(el.textContent).toContain('A key that never expires keeps working until you delete it');
  await act(async () => button(el, '1 year')!.click());
  await act(async () => button(el, 'Create registration key')!.click());
  await vi.waitFor(() => expect(el.textContent).toContain('example-key-shown-once'));
  expect(calls.create).toHaveBeenCalledWith({
    serverId: 'server',
    label: 'Build box',
    lifetime: 365,
  });
  expect(el.textContent).toContain('Build box is ready.');
  expect(el.textContent).toContain('Expires 2027-02-28.');
  await shot(el, 'api-keys-created');
  await act(async () => button(el, 'Done')!.click());
  expect(el.textContent).not.toContain('example-key-shown-once');
});

it('asks before deleting a registration key, and says when a copy fails', async () => {
  calls.remove.mockResolvedValue(undefined);
  calls.reveal.mockRejectedValue(new Error('The server refused.'));
  const el = await render();
  await act(async () => button(el, 'Delete CI runner')!.click());
  expect(el.textContent).toContain('Delete?');
  await shot(el, 'api-keys-delete');
  await act(async () => button(el, 'Delete')!.click());
  expect(calls.remove).toHaveBeenCalledWith({ serverId: 'server', keyId: 'ci' });

  await act(async () => button(el, 'Copy reviewer')!.click());
  await vi.waitFor(() => expect(calls.toastError).toHaveBeenCalled());
  expect(calls.reveal).toHaveBeenCalledWith({ serverId: 'server', keyId: 'agent' });
});
