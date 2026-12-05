import type * as MeetBuddyIntroModule from '@switch-console/chat-ui/components/meet-buddy-intro';
/**
 * Meet switch-buddy's start choices settle once and stay as they first were:
 * the row of providers does not change under the eye as later checks come
 * back. A choice made before this computer is ready starts once it is.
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
vi.mock('@switch-console/chat-ui/components/meet-buddy-intro', async (importOriginal) => ({
  ...(await importOriginal<typeof MeetBuddyIntroModule>()),
  MeetBuddyIntro: ({ after }: { after: React.ReactNode }) => <div>{after}</div>,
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

/** Every button but the heading's explanation of what a provider is. */
function buttons(): string[] {
  return [...container!.querySelectorAll('button')]
    .filter((b) => !b.closest('h2'))
    .map((b) => b.textContent ?? '');
}

describe('MeetBuddyPage', () => {
  it('waits while the providers are being checked', async () => {
    await render();
    expect(container!.textContent).toContain('Checking AI providers');
  });

  it('settles on the providers first found ready, and keeps them as later checks come back', async () => {
    // Claude ready and Codex known: decided, without waiting for the others.
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(buttons()).toEqual(['Claude CodeSigned in locally', 'use other providers']);

    // Codex signs in afterwards: the row stays as it first was.
    state.computer = machine(ready('claude'), ready('codex'));
    await render();
    expect(buttons()).toEqual(['Claude CodeSigned in locally', 'use other providers']);
  });

  it('offers to set one up, or skip, when none is ready', async () => {
    state.computer = machine(...agentProviders().map((provider) => signedOut(provider.id)));
    await render();
    expect(buttons()).toEqual(['Set up AI provider', 'Skip']);
  });

  it("goes by Console's own early check until this computer reports", async () => {
    state.early = [ready('codex'), signedOut('claude')];
    await render();
    expect(buttons()).toEqual(['OpenAI CodexSigned in locally', 'use other providers']);
  });

  it('starts a provider chosen before this computer is ready, once it is', async () => {
    state.early = [ready('claude'), signedOut('codex')];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render();

    await act(async () =>
      [...container!.querySelectorAll('button')]
        .find((b) => b.textContent?.startsWith('Claude Code'))!
        .click()
    );
    expect(state.createBuddy).not.toHaveBeenCalled();

    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();

    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'm-1', provider: 'claude' })
    );
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
  });

  it('asks to turn this computer on when a provider is picked while it is off, then starts it', async () => {
    state.computer = { kind: 'off' };
    state.early = [ready('claude'), signedOut('codex')];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render();

    await click('Claude Code');
    expect(container!.textContent).toContain('Let Switch run agents on this computer?');
    expect(container!.textContent).toContain(
      'Acme (switch.example.com) will be able to start, change and stop agents on this computer'
    );
    // One question at a time: the page's own button waits behind it.
    expect(buttons()).not.toContain('Run switch-buddy on this computer');
    expect(state.turnOn).not.toHaveBeenCalled();
    expect(state.createBuddy).not.toHaveBeenCalled();

    await click('Allow and start');
    expect(state.turnOn).toHaveBeenCalledTimes(1);
    expect(state.createBuddy).not.toHaveBeenCalled();

    state.computer = { kind: 'starting' };
    await render();
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'm-1', provider: 'claude' })
    );
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
  });

  it('starts nothing when the person will not turn this computer on, and still offers to', async () => {
    state.computer = { kind: 'off' };
    state.early = [ready('claude'), signedOut('codex')];
    await render();

    await click('Claude Code');
    await click('Cancel');
    expect(state.turnOn).not.toHaveBeenCalled();
    expect(container!.textContent).not.toContain('Let Switch run agents on this computer?');
    // No spinner left on the tile: it can be picked again.
    const tile = [...container!.querySelectorAll('button')].find((b) =>
      b.textContent?.startsWith('Claude Code')
    )!;
    expect(tile.disabled).toBe(false);
    expect(tile.querySelector('[data-provider-icon="claude"]')).not.toBeNull();
    expect(buttons()).toContain('Run switch-buddy on this computer');

    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();
    expect(state.createBuddy).not.toHaveBeenCalled();
  });

  it('tells the page holding it when the person opens the other providers', async () => {
    state.computer = machine(ready('claude'), signedOut('codex'));
    await render();

    await act(async () =>
      [...container!.querySelectorAll('button')]
        .find((b) => b.textContent === 'use other providers')!
        .click()
    );

    expect(onSetupOpened).toHaveBeenCalledTimes(1);
  });

  it('offers to open the buddy someone already has, and nothing else', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-max' }];
    state.computer = { kind: 'off' };
    await render();
    expect(buttons()).toEqual(['Open switch-buddy']);
    expect(container!.textContent).not.toContain('Switch Console needs your OK');
  });

  it('offers nothing to pick until the person’s agents are known', async () => {
    state.agents = undefined;
    state.computer = machine(ready('claude'));
    await render();
    expect(buttons()).toEqual([]);
    expect(container!.textContent).toContain('Checking AI providers');
  });
});
