/**
 * Signing a provider in through a browser on another machine, as the web
 * dashboard does: offered first where the machine's controller can, and an
 * update note in its place where the controller is too old.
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

import { BROWSER_SIGN_IN_UPDATE_NOTE } from '@switch-console/chat-ui/model/provider-catalogue';
import { GiveMachineLogin } from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import type { AgentProviderId } from '@shared/core/providers/agent-provider-registry';
import '@renderer/index.css';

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

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  giveMachineLogin.mockReset();
  machineLoginOutcome.mockReset();
  machineSealingKey.mockReset().mockResolvedValue({
    state: 'verified',
    fingerprint: '6668 7aad f862 bd77 6c8f c18b 8e9f 8e20',
    source: 'pinned',
  });
  startBrowserSignIn.mockReset().mockResolvedValue({ operationId: 'op-7' });
  readBrowserSignIn.mockReset().mockResolvedValue({
    state: 'open',
    url: 'https://auth.example.com/device',
    userCode: null,
    needsCode: true,
  });
  sendSignInCode.mockReset().mockResolvedValue(undefined);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
}

async function render(machine: OwnedMachine, provider: AgentProviderId): Promise<HTMLElement> {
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
          provider={provider}
          onClose={() => {}}
        />
      </QueryClientProvider>
    )
  );
  await settle();
  return container;
}

function button(el: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...el.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === text
  );
}

/** The login kinds offered, in order, and the one picked. */
function kinds(el: HTMLElement): { offered: string[]; picked: string | null } {
  const options = [...el.querySelectorAll<HTMLElement>('[aria-pressed]')];
  return {
    offered: options.map((option) => option.getAttribute('aria-label')!),
    picked:
      options
        .find((option) => option.getAttribute('aria-pressed') === 'true')
        ?.getAttribute('aria-label') ?? null,
  };
}

describe('signing in through a browser on another machine', () => {
  it.each([
    ['claude', ['Sign in with browser', 'Setup token', 'API key', 'Vertex AI']],
    ['codex', ['Sign in with browser', 'API key']],
  ] as const)(
    'offers %s on Switch Cloud the browser first, beside its pasted logins',
    async (provider, offered) => {
      const el = await render(BOX, provider);
      expect(kinds(el)).toEqual({ offered, picked: 'Sign in with browser' });
      expect(button(el, 'Start sign-in')).toBeDefined();
    }
  );

  it.each(['cursor', 'antigravity'] as const)(
    'gives %s on Switch Cloud its browser sign-in, its only login there',
    async (provider) => {
      const el = await render(BOX, provider);
      expect(el.textContent).toContain('on a page that opens in a new tab');
      expect(button(el, 'Start sign-in')).toBeDefined();
    }
  );

  it('keeps the pasted logins beside an update note on a controller too old to sign in through a browser', async () => {
    const el = await render({ ...BOX, browserSignIn: false }, 'codex');
    expect(el.querySelector('[role="note"]')?.textContent).toBe(BROWSER_SIGN_IN_UPDATE_NOTE);
    expect(el.textContent).toContain('Paste an OpenAI API key.');
    expect(button(el, 'Start sign-in')).toBeUndefined();
  });

  it('says only to update a Switch Cloud box too old for Cursor’s browser sign-in', async () => {
    const el = await render({ ...BOX, browserSignIn: false }, 'cursor');
    expect(el.textContent).toBe(`${BROWSER_SIGN_IN_UPDATE_NOTE}Close`);
  });

  it('starts the sign-in on the machine and sends it the code the page showed', async () => {
    const el = await render(BOX, 'claude');
    await act(async () => button(el, 'Start sign-in')!.click());
    await vi.waitFor(async () => {
      await settle();
      expect(el.querySelector('[aria-label="Sign-in code"]')).not.toBeNull();
    });
    expect(startBrowserSignIn).toHaveBeenCalledWith({
      serverId: 'server-1',
      machineId: 'controller-1',
      provider: 'claude',
    });
    expect(readBrowserSignIn).toHaveBeenCalledWith({
      serverId: 'server-1',
      machineId: 'controller-1',
      operationId: 'op-7',
    });

    const field = el.querySelector<HTMLInputElement>('[aria-label="Sign-in code"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(
        field,
        'abc#def'
      );
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button(el, 'Send code')!.click());
    await settle();
    expect(sendSignInCode).toHaveBeenCalledWith({
      serverId: 'server-1',
      operationId: 'op-7',
      code: 'abc#def',
    });
  });
});
