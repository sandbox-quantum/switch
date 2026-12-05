/**
 * Meet switch-buddy on this computer, in buddy's real frame: its start
 * choices settle once and stay as they first were (the row of providers does
 * not change under the eye as later checks come back); a provider picked
 * while this computer runs no agents asks first, then Setting up switch-buddy
 * makes buddy here once it is ready.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as CloudBuddyMachineModule from '@renderer/features/switch-buddy/use-cloud-buddy-machine';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
  // Drawn at rest, as with reduced motion: buddy's lines are all said and the card is out.
  const matchMedia = window.matchMedia.bind(window);
  window.matchMedia = (query: string) =>
    query.includes('prefers-reduced-motion')
      ? ({
          matches: true,
          media: query,
          onchange: null,
          addEventListener: () => {},
          removeEventListener: () => {},
          addListener: () => {},
          removeListener: () => {},
          dispatchEvent: () => false,
        } as MediaQueryList)
      : matchMedia(query);
});

type Reported = { provider: string; ready: boolean; problem: string | null; detail: null };

const state = vi.hoisted(() => ({
  computer: { kind: 'starting' } as
    | { kind: 'off' }
    | { kind: 'starting' }
    | { kind: 'ready'; machine: { id: string; providers: Reported[] } }
    | { kind: 'failed'; error: string },
  early: null as Reported[] | null,
  agents: [] as { agentId: string; name: string }[] | undefined,
  createBuddy: vi.fn(),
  turnOn: vi.fn(async () => {}),
}));

vi.mock('@renderer/features/switch-buddy/use-this-computer', () => ({
  useThisComputer: () => ({
    state: state.computer,
    recheck: vi.fn(),
    earlyProviders: state.early,
    retry: vi.fn(),
    turnOn: state.turnOn,
  }),
}));
vi.mock('@renderer/features/switch-buddy/create-buddy', () => ({
  createBuddy: state.createBuddy,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  MANAGED_AGENTS_KEY: 'managed-agents',
  useManagedAgents: () => ({ data: state.agents, error: null, refetch: vi.fn() }),
}));
// A server without cloud agents: the buddy runs on this computer. Where it
// runs on Switch Cloud is covered by `meet-buddy-placement.test.ts`.
vi.mock('@renderer/features/cloud-agents/use-cloud-agents', () => ({
  useCloudMachines: () => ({ data: undefined, error: null, refetch: vi.fn() }),
}));
vi.mock('@renderer/features/switch-buddy/use-cloud-buddy-machine', async (importOriginal) => ({
  ...(await importOriginal<typeof CloudBuddyMachineModule>()),
  useCloudBuddyMachine: () => ({
    state: { kind: 'starting', line: '' },
    retry: vi.fn(),
    refresh: vi.fn(),
  }),
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    statusFor: () => ({ user: { name: 'Max Tam', email: null } }),
    serverById: () => ({ name: 'Acme', url: 'https://switch.example.com' }),
  },
}));
vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: 'emlight' }),
}));
vi.mock('@renderer/lib/components/agent-icon', () => ({
  AgentIcon: ({ id }: { id: string }) => <span data-provider-icon={id} />,
}));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: vi.fn() }));

import { MeetBuddyPage } from '@renderer/features/switch-buddy/meet-buddy-page';
import '@renderer/index.css';
import { agentProviders } from '@shared/core/providers/agent-provider-registry';

let container: HTMLDivElement | null = null;
let root: Root | null = null;
const onCreated = vi.fn();
const onSkip = vi.fn();
const onSetupOpened = vi.fn();

const ready = (provider: string): Reported => ({
  provider,
  ready: true,
  problem: null,
  detail: null,
});
const signedOut = (provider: string): Reported => ({
  provider,
  ready: false,
  problem: 'not signed in',
  detail: null,
});

function machine(...providers: Reported[]) {
  return { kind: 'ready' as const, machine: { id: 'm-1', providers } };
}

beforeEach(() => {
  state.computer = { kind: 'starting' };
  state.early = null;
  state.agents = [];
  state.createBuddy.mockReset();
  state.turnOn.mockClear();
  onCreated.mockReset();
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render() {
  if (!root) {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  }
  // A new callback each time, so the page renders again with what the hooks
  // now say (it is memoised on its props).
  await act(async () =>
    root!.render(
      <MeetBuddyPage
        serverId="srv-1"
        workspaceId="ws-1"
        cloudOffered={false}
        onCreated={(agent) => onCreated(agent)}
        onSkip={onSkip}
        onSetupOpened={onSetupOpened}
      />
    )
  );
}

function click(text: string) {
  const found = [...container!.querySelectorAll('button')].find((b) =>
    b.textContent?.startsWith(text)
  );
  if (!found) throw new Error(`No button "${text}" in: ${container!.textContent}`);
  return act(async () => found.click());
}

function buttons(): string[] {
  return [...container!.querySelectorAll('button')].map((b) => b.textContent ?? '');
}

function heading(): string | null {
  return container!.querySelector('h1')?.textContent ?? null;
}

describe('Meet switch-buddy on this computer', () => {
  it('is said in buddy’s own frame, the way the dashboard says it', async () => {
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(heading()).toBe('Meet switch-buddy');
    const said = [...container!.querySelectorAll('[aria-live] p')].map((p) => p.textContent);
    expect(said[0]).toBe('Hey Max! I’ll be your assistant for everything Switch Rooms.');
    expect(said).toHaveLength(3);
    expect(container!.textContent).not.toContain('Your first AI assistant in Switch Rooms');
  });

  it('waits while the providers are being checked', async () => {
    await render();
    expect(container!.textContent).toContain('Checking AI providers');
  });

  it('settles on the providers first found ready, and keeps them as later checks come back', async () => {
    // Claude ready and Codex known: decided, without waiting for the others.
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(buttons()).toEqual(['Claude CodeSigned in on this computer', 'use other providers']);

    // Codex signs in afterwards: the row stays as it first was.
    state.computer = machine(ready('claude'), ready('codex'));
    await render();
    expect(buttons()).toEqual(['Claude CodeSigned in on this computer', 'use other providers']);
  });

  it('offers to set one up, or skip, when none is ready', async () => {
    state.computer = machine(...agentProviders().map((provider) => signedOut(provider.id)));
    await render();
    expect(buttons()).toEqual(['Set up AI provider', 'Skip']);
    await click('Skip');
    expect(onSkip).toHaveBeenCalledTimes(1);
  });

  it("goes by Console's own early check until this computer reports", async () => {
    state.early = [ready('codex'), signedOut('claude')];
    await render();
    expect(buttons()).toEqual(['OpenAI CodexSigned in on this computer', 'use other providers']);
  });

  it('asks to let Switch run agents here when a provider is picked while it is off, then sets buddy up', async () => {
    state.computer = { kind: 'off' };
    state.early = [ready('claude'), signedOut('codex')];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render();

    await click('Claude Code');
    expect(container!.textContent).toContain('Let Switch run agents on this computer?');
    expect(container!.textContent).toContain(
      'Acme (switch.example.com) will be able to start, change and stop agents on this computer'
    );
    expect(state.turnOn).not.toHaveBeenCalled();
    expect(state.createBuddy).not.toHaveBeenCalled();

    await click('Allow and start');
    expect(state.turnOn).toHaveBeenCalledTimes(1);
    expect(heading()).toBe('Setting up switch-buddy');
    expect(container!.textContent).toContain('Getting your device ready');
    expect(state.createBuddy).not.toHaveBeenCalled();

    state.computer = { kind: 'starting' };
    await render();
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'm-1', provider: 'claude' })
    );
    await act(async () => await new Promise((resolve) => setTimeout(resolve, 1500)));
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
  });

  it('starts nothing when the person will not let it run here, and can still pick', async () => {
    state.computer = { kind: 'off' };
    state.early = [ready('claude'), signedOut('codex')];
    await render();

    await click('Claude Code');
    await click('Cancel');
    expect(state.turnOn).not.toHaveBeenCalled();
    expect(container!.textContent).not.toContain('Let Switch run agents on this computer?');
    const tile = [...container!.querySelectorAll('button')].find((b) =>
      b.textContent?.startsWith('Claude Code')
    )!;
    expect(tile.disabled).toBe(false);

    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(state.createBuddy).not.toHaveBeenCalled();
  });

  it('opens Set up an AI provider for the other providers, and tells the page holding it', async () => {
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();

    await click('use other providers');

    expect(onSetupOpened).toHaveBeenCalledTimes(1);
    expect(heading()).toBe('Set up an AI provider');
    expect(buttons()).toContain('Back');
    expect(buttons()).toContain('Skip for now');
  });

  it('offers to open the buddy someone already has, and nothing else', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-max' }];
    state.computer = { kind: 'off' };
    await render();
    expect(buttons()).toEqual(['Open switch-buddy']);
    expect(container!.querySelector('main')).toBeNull();
  });

  it('says nothing and offers nothing until the person’s agents are known', async () => {
    state.agents = undefined;
    state.computer = machine(ready('claude'));
    await render();
    expect(buttons()).toEqual([]);
    expect(container!.querySelector('[aria-live]')).toBeNull();
  });
});
