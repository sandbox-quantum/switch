/**
 * Signing a machine in through a browser from Console: offered first where
 * the machine's controller says it can (a Switch Cloud box, say), run on the
 * machine through Switch, with its page opened in the system browser rather
 * than through the link confirmation, which would close the dialog: opened
 * once by itself, and again on request. Someone whose Claude Code here runs
 * on Vertex AI gets Vertex AI first, and anyone is pointed to it from Claude's
 * browser sign-in. A machine that can't is not offered it, and is told to
 * update where that would help; one on a server too old to say is neither
 * offered it nor told to update.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const startMachineBrowserSignIn = vi.hoisted(() => vi.fn());
const machineBrowserSignIn = vi.hoisted(() => vi.fn());
const sendMachineSignInCode = vi.hoisted(() => vi.fn());
const giveMachineLogin = vi.hoisted(() => vi.fn());
const machineLoginOutcome = vi.hoisted(() => vi.fn());
const machineSealingKey = vi.hoisted(() => vi.fn());
const openExternal = vi.hoisted(() => vi.fn());
const localClaudeUsesVertex = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    featureFlags: { get: async () => ({ success: false }) },
    managedAgents: {
      startMachineBrowserSignIn,
      machineBrowserSignIn,
      sendMachineSignInCode,
      giveMachineLogin,
      machineLoginOutcome,
      machineSealingKey,
      localClaudeUsesVertex,
    },
    app: { openExternal },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

import type { BrowserSignInState } from '@switch-console/chat-ui/contracts/machine-logins';
import { BROWSER_SIGN_IN_UPDATE_NOTE } from '@switch-console/chat-ui/model/provider-catalogue';
import {
  GiveMachineLogin,
  machineLoginKinds,
} from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import { allFeatureFlagsOff } from '@shared/core/feature-flags/feature-flags';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import type { AgentProviderId } from '@shared/core/providers/agent-provider-registry';
import '@renderer/index.css';

const FINGERPRINT = '6668 7aad f862 bd77 6c8f c18b 8e9f 8e20';
const PAGE = 'https://claude.ai/oauth/authorize?code=true&state=s';

const BOX: OwnedMachine = {
  id: 'controller-1',
  name: 'Switch Cloud',
  kind: 'ec2',
  state: 'online',
  providers: [],
  acceptsLogins: true,
  browserSignIn: true,
  cloud: true,
  workspacesDir: null,
  os: null,
  lastSeenAt: null,
  local: null,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  startMachineBrowserSignIn.mockReset().mockResolvedValue({ operationId: 'op-b' });
  machineBrowserSignIn.mockReset();
  sendMachineSignInCode.mockReset().mockResolvedValue(undefined);
  giveMachineLogin.mockReset().mockResolvedValue({ operationId: 'op-1' });
  machineLoginOutcome.mockReset().mockResolvedValue({ state: 'succeeded' });
  machineSealingKey
    .mockReset()
    .mockResolvedValue({ state: 'verified', fingerprint: FINGERPRINT, source: 'pinned' });
  openExternal.mockReset().mockResolvedValue({ success: true });
  localClaudeUsesVertex.mockReset().mockResolvedValue(false);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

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
          ready={async () => {}}
        />
      </QueryClientProvider>
    )
  );
  await settle();
  return container;
}

async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
}

function byLabel<T extends HTMLElement>(el: HTMLElement, label: string): T {
  const found = el.querySelector<T>(`[aria-label="${label}"]`);
  expect(found, `nothing labelled ${label}`).not.toBeNull();
  return found!;
}

function button(el: HTMLElement, text: string): HTMLButtonElement {
  const found = [...el.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === text
  );
  expect(found, `no ${text} button`).toBeDefined();
  return found!;
}

async function click(element: HTMLElement): Promise<void> {
  await act(async () => element.click());
  await settle();
}

async function type(field: HTMLInputElement, value: string): Promise<void> {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

/** Waits out the dialog's polling until `check` passes. */
async function until(check: () => void): Promise<void> {
  await vi.waitFor(
    async () => {
      await settle();
      check();
    },
    { timeout: 6000, interval: 100 }
  );
}

describe('signing a machine in through a browser', () => {
  it('offers it first where the machine can, and only there', () => {
    const kinds = (machine: Pick<OwnedMachine, 'cloud' | 'browserSignIn'>, id: AgentProviderId) =>
      machineLoginKinds(machine, id, allFeatureFlagsOff()).kinds.map((kind) => kind.value);
    expect(kinds(BOX, 'claude')).toEqual(['browser', 'setup-token', 'api-key', 'vertex']);
    // Cursor takes nothing pasted on a cloud box: the browser is its only way in.
    expect(kinds(BOX, 'cursor')).toEqual(['browser']);
    expect(kinds({ ...BOX, browserSignIn: false }, 'cursor')).toEqual([]);
    expect(kinds({ ...BOX, browserSignIn: null }, 'cursor')).toEqual([]);
    expect(
      machineLoginKinds({ ...BOX, browserSignIn: null }, 'claude', allFeatureFlagsOff()).browserNote
    ).toBeNull();
    expect(
      machineLoginKinds({ ...BOX, browserSignIn: false }, 'claude', allFeatureFlagsOff())
    ).toEqual({
      kinds: [
        { value: 'setup-token', label: 'Setup token' },
        { value: 'api-key', label: 'API key' },
        { value: 'vertex', label: 'Vertex AI' },
      ],
      browserNote: BROWSER_SIGN_IN_UPDATE_NOTE,
    });
  });

  it('offers a provider the server does not offer nothing to give, as before; with its flag on, its sign-ins', () => {
    const headless = { cloud: false, browserSignIn: true } as const;
    const off = allFeatureFlagsOff();
    const on = { ...off, additional_agent_providers: true };
    expect(machineLoginKinds(headless, 'copilot', off).kinds).toEqual([]);
    expect(machineLoginKinds(headless, 'kiro', off).kinds).toEqual([]);
    expect(machineLoginKinds(headless, 'copilot', on).kinds.map((kind) => kind.value)).toEqual([
      'browser',
      'api-key',
    ]);
    // A GA provider is offered the same either way.
    expect(machineLoginKinds(headless, 'codex', on)).toEqual(
      machineLoginKinds(headless, 'codex', off)
    );
  });

  it('starts it on the machine, opens its page in the system browser, sends the code, and says it signed in', async () => {
    let after: BrowserSignInState = { state: 'open', url: PAGE, userCode: null, needsCode: true };
    machineBrowserSignIn
      .mockResolvedValueOnce({ state: 'starting' })
      .mockImplementation(async () => after);
    sendMachineSignInCode.mockImplementation(async () => {
      after = { state: 'succeeded' };
    });
    const el = await render(BOX, 'claude');

    expect(byLabel(el, 'Sign in with browser').getAttribute('aria-pressed')).toBe('true');
    expect(el.textContent).toContain('Claude then shows a code: paste it here.');
    expect(el.textContent).not.toContain(BROWSER_SIGN_IN_UPDATE_NOTE);
    // The machine seals what it signs in with itself: no key of Console's is involved.
    expect(el.textContent).not.toContain(FINGERPRINT);

    await click(button(el, 'Start sign-in'));
    expect(startMachineBrowserSignIn).toHaveBeenCalledExactlyOnceWith({
      serverId: 'server-1',
      machineId: 'controller-1',
      provider: 'claude',
    });
    await until(() => expect(el.querySelector('a')).not.toBeNull());
    expect(machineBrowserSignIn).toHaveBeenCalledWith({
      serverId: 'server-1',
      machineId: 'controller-1',
      operationId: 'op-b',
    });
    // Opened by itself, once, as soon as the machine names the page.
    expect(openExternal).toHaveBeenCalledExactlyOnceWith(PAGE);
    expect(el.textContent).toContain('Sign in with your Claude account on the page that opened');
    const page = el.querySelector('a')!;
    expect(page.textContent).toContain('Open the page again');
    expect(page.getAttribute('href')).toBe(PAGE);
    const reads = machineBrowserSignIn.mock.calls.length;
    await until(() => expect(machineBrowserSignIn.mock.calls.length).toBeGreaterThan(reads));
    expect(openExternal).toHaveBeenCalledTimes(1);

    const opened = vi.spyOn(window, 'open');
    await click(page);
    expect(openExternal).toHaveBeenCalledTimes(2);
    expect(openExternal).toHaveBeenLastCalledWith(PAGE);
    expect(opened).not.toHaveBeenCalled();
    opened.mockRestore();

    await type(byLabel<HTMLInputElement>(el, 'Sign-in code'), ' abc#def ');
    await click(button(el, 'Send code'));
    expect(sendMachineSignInCode).toHaveBeenCalledExactlyOnceWith({
      serverId: 'server-1',
      operationId: 'op-b',
      code: 'abc#def',
    });
    await until(() =>
      expect(el.textContent).toContain('Signed in: Claude Code signs in on Switch Cloud.')
    );
    expect(button(el, 'Done')).toBeDefined();
    expect(giveMachineLogin).not.toHaveBeenCalled();
  });

  it('offers Vertex AI first to someone whose Claude Code here runs on it, the browser next', async () => {
    localClaudeUsesVertex.mockResolvedValue(true);
    const el = await render(BOX, 'claude');
    const order = [
      ...el.querySelectorAll<HTMLElement>('[aria-label="Claude Code login"] [aria-label]'),
    ].map((option) => option.getAttribute('aria-label'));
    expect(order).toEqual(['Vertex AI', 'Sign in with browser', 'Setup token', 'API key']);
    expect(byLabel(el, 'Vertex AI').getAttribute('aria-pressed')).toBe('true');
    expect(byLabel(el, 'Service account key')).toBeDefined();
    expect(startMachineBrowserSignIn).not.toHaveBeenCalled();
  });

  it('keeps the browser first for everyone else, and asks only about Claude', async () => {
    const el = await render(BOX, 'claude');
    expect(byLabel(el, 'Sign in with browser').getAttribute('aria-pressed')).toBe('true');
    expect(localClaudeUsesVertex).toHaveBeenCalledTimes(1);
    await act(async () => root!.unmount());
    root = null;
    container?.remove();

    localClaudeUsesVertex.mockClear().mockResolvedValue(true);
    // Cursor takes only the browser sign-in here, so it is the one way shown.
    const cursor = await render(BOX, 'cursor');
    expect(button(cursor, 'Start sign-in')).toBeDefined();
    expect(cursor.textContent).not.toContain('Use Vertex AI instead');
    expect(localClaudeUsesVertex).not.toHaveBeenCalled();
  });

  it("switches Claude's browser sign-in to Vertex AI in one click", async () => {
    const el = await render(BOX, 'claude');
    expect(el.textContent).toContain(
      'Use Claude through Vertex AI or your company’s Google Cloud?'
    );
    await click(button(el, 'Use Vertex AI instead'));
    expect(byLabel(el, 'Vertex AI').getAttribute('aria-pressed')).toBe('true');
    expect(byLabel(el, 'Google Cloud project')).toBeDefined();
    expect(el.textContent).not.toContain('Use Vertex AI instead');
    expect(startMachineBrowserSignIn).not.toHaveBeenCalled();
  });

  it('says why the machine could not start it, and offers to start again', async () => {
    startMachineBrowserSignIn.mockRejectedValue(
      new Error('This machine is still starting. Try again in a moment.')
    );
    const el = await render(BOX, 'claude');
    await click(button(el, 'Start sign-in'));
    await until(() => expect(el.textContent).toContain('This machine is still starting.'));
    expect(button(el, 'Start again')).toBeDefined();
  });

  it('keeps the sealing key note for what is pasted', async () => {
    const el = await render(BOX, 'claude');
    await click(byLabel(el, 'Setup token'));
    await until(() => expect(el.textContent).toContain(FINGERPRINT));
  });

  it('neither offers it nor blames the machine where the server is too old to say', async () => {
    const el = await render({ ...BOX, browserSignIn: null }, 'claude');
    expect(el.querySelector('[aria-label="Sign in with browser"]')).toBeNull();
    expect(byLabel(el, 'Setup token').getAttribute('aria-pressed')).toBe('true');
    expect(el.textContent).not.toContain(BROWSER_SIGN_IN_UPDATE_NOTE);
    expect(el.textContent).not.toContain('Start sign-in');
  });

  it('does not offer it where the machine cannot, and says to update it', async () => {
    const el = await render({ ...BOX, browserSignIn: false }, 'claude');
    expect(el.querySelector('[aria-label="Sign in with browser"]')).toBeNull();
    expect(byLabel(el, 'Setup token').getAttribute('aria-pressed')).toBe('true');
    expect(el.textContent).toContain(BROWSER_SIGN_IN_UPDATE_NOTE);
    expect(el.textContent).not.toContain('Start sign-in');
  });
});
