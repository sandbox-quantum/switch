/**
 * Codex on a Switch Cloud box: its own sign-in can't work there, so Console
 * never offers "This computer's sign-in" for one, only an OpenAI API key. A
 * machine of the person's own keeps both.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const giveMachineLogin = vi.hoisted(() => vi.fn());
const machineLoginOutcome = vi.hoisted(() => vi.fn());
const machineSealingKey = vi.hoisted(() => vi.fn());
const startBrowserSignIn = vi.hoisted(() => vi.fn());
const readBrowserSignIn = vi.hoisted(() => vi.fn());
const sendSignInCode = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    managedAgents: {
      giveMachineLogin,
      machineLoginOutcome,
      machineSealingKey,
      startBrowserSignIn,
      readBrowserSignIn,
      sendSignInCode,
    },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

import { providerLoginKinds } from '@switch-console/chat-ui/model/provider-catalogue';
import { GiveMachineLogin } from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import '@renderer/index.css';

const FINGERPRINT = '6668 7aad f862 bd77 6c8f c18b 8e9f 8e20';

const BOX: OwnedMachine = {
  id: 'controller-1',
  name: 'cloud-box',
  kind: 'ec2',
  state: 'online',
  providers: [],
  acceptsLogins: true,
  cloud: true,
  workspacesDir: null,
  os: null,
  lastSeenAt: null,
  local: null,
  browserSignIn: true,
};

const OWN: OwnedMachine = {
  ...BOX,
  id: 'controller-2',
  name: 'studio',
  kind: 'console',
  cloud: false,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  giveMachineLogin.mockReset().mockResolvedValue({ operationId: 'op-1' });
  machineLoginOutcome.mockReset().mockResolvedValue({ state: 'succeeded' });
  machineSealingKey
    .mockReset()
    .mockResolvedValue({ state: 'verified', fingerprint: FINGERPRINT, source: 'pinned' });
  startBrowserSignIn.mockReset().mockResolvedValue({ operationId: 'browser-op-1' });
  readBrowserSignIn.mockReset().mockResolvedValue({ state: 'starting' });
  sendSignInCode.mockReset().mockResolvedValue(undefined);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(machine: OwnedMachine): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <GiveMachineLogin
          serverId="server-1"
          machine={machine}
          provider="codex"
          onClose={() => {}}
        />
      </QueryClientProvider>
    )
  );
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
  return container;
}

describe('giving Codex a login on Switch Cloud', () => {
  it("offers a cloud box only an OpenAI API key, never Codex's own sign-in", async () => {
    expect(providerLoginKinds('codex', true, true).map((kind) => kind.value)).toEqual(['api-key']);
    const el = await render(BOX);
    expect(el.textContent).not.toContain("This computer's sign-in");
    expect(el.textContent).toContain('Paste an OpenAI API key.');
  });

  it("keeps Codex's own sign-in for a machine of the person's own", async () => {
    const el = await render(OWN);
    expect(el.textContent).toContain("This computer's sign-in");
  });

  it('offers browser sign-in for Codex on a cloud box', async () => {
    const el = await render(BOX);
    expect(el.textContent).toContain('Sign in with a browser');
  });

  it('calls startBrowserSignIn when browser sign-in is started', async () => {
    readBrowserSignIn.mockResolvedValue({
      state: 'open',
      url: 'https://example.com/auth',
      userCode: 'ABCD-1234',
      needsCode: false,
    });
    const el = await render(BOX);
    const browserTab = el.querySelector('button[role="tab"]');
    expect(browserTab?.textContent).toContain('Sign in with a browser');
    if (browserTab) await act(async () => browserTab.dispatchEvent(new MouseEvent('click')));
    for (let i = 0; i < 5; i++) await act(async () => await Promise.resolve());
    const continueButton = [...el.querySelectorAll('button')].find((btn) =>
      btn.textContent?.includes('Continue')
    );
    if (continueButton) await act(async () => continueButton.click());
    for (let i = 0; i < 5; i++) await act(async () => await Promise.resolve());
    expect(startBrowserSignIn).toHaveBeenCalledWith({
      serverId: 'server-1',
      machineId: 'controller-1',
      provider: 'codex',
    });
  });

  it('renders browser sign-in state when operation is open', async () => {
    readBrowserSignIn.mockResolvedValue({
      state: 'open',
      url: 'https://example.com/auth',
      userCode: 'ABCD-1234',
      needsCode: false,
    });
    const el = await render(BOX);
    const browserTab = el.querySelector('button[role="tab"]');
    if (browserTab) await act(async () => browserTab.dispatchEvent(new MouseEvent('click')));
    for (let i = 0; i < 5; i++) await act(async () => await Promise.resolve());
    const continueButton = [...el.querySelectorAll('button')].find((btn) =>
      btn.textContent?.includes('Continue')
    );
    if (continueButton) await act(async () => continueButton.click());
    for (let i = 0; i < 20; i++) await act(async () => await Promise.resolve());
    expect(el.textContent).toContain('ABCD-1234');
  });
});
