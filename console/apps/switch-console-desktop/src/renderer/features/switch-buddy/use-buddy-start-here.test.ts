// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import type { MachineProvider, OwnedMachine } from '@shared/core/managed-agents/managed-agents';

const state = vi.hoisted(() => ({
  machines: [] as OwnedMachine[] | undefined,
}));
const rpc = vi.hoisted(() => ({
  embeddedController: {
    precheckProviders: vi.fn(),
    precheckedProviders: vi.fn(async (): Promise<MachineProvider[] | null> => null),
  },
}));
vi.mock('@renderer/lib/ipc', () => ({ rpc }));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  MANAGED_AGENTS_KEY: 'managed-agents',
  useOwnedMachines: () => ({ data: state.machines }),
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({ useFeatureFlags: () => ({}) }));

const { buddyStartHere, pendingBuddyTooltip, useBuddyStartHere } =
  await import('./use-buddy-start-here');

const OFFERED = [
  { id: 'claude', name: 'Claude Code' },
  { id: 'codex', name: 'Codex' },
  { id: 'cursor', name: 'Cursor' },
];

function provider(id: string, ready: boolean, problem: string | null = null): MachineProvider {
  return {
    provider: id,
    ready,
    problem: ready ? null : (problem ?? 'not logged in'),
    detail: null,
    loginHelps: true,
  };
}

const decide = (
  reported: MachineProvider[],
  prechecked: MachineProvider[] = [],
  outOfPatience = false
) => buddyStartHere({ offered: OFFERED, reported, prechecked, outOfPatience });

describe('buddyStartHere', () => {
  it('offers the provider signed in on this computer', () => {
    expect(
      decide([provider('claude', true), provider('codex', false), provider('cursor', false)])
    ).toEqual({ kind: 'ready', provider: { id: 'claude', name: 'Claude Code' } });
  });

  it('offers the first in Meet switch-buddy’s order when several are signed in', () => {
    expect(
      decide([provider('cursor', true), provider('codex', true), provider('claude', true)])
    ).toEqual({ kind: 'ready', provider: { id: 'claude', name: 'Claude Code' } });
    expect(
      decide([provider('cursor', true), provider('codex', true), provider('claude', false)])
    ).toEqual({ kind: 'ready', provider: { id: 'codex', name: 'Codex' } });
  });

  it('offers none when every provider is known and none is signed in', () => {
    expect(
      decide([
        provider('claude', false),
        provider('codex', false, 'not installed'),
        provider('cursor', false),
      ])
    ).toEqual({ kind: 'none' });
  });

  it('is not known while the checks that decide it are out', () => {
    expect(decide([])).toEqual({ kind: 'checking' });
    expect(
      decide([provider('claude', false, 'login not checked yet'), provider('codex', false)])
    ).toEqual({ kind: 'checking' });
  });

  it('goes by what is known once out of patience, and nothing known is none', () => {
    expect(decide([], [], true)).toEqual({ kind: 'none' });
    expect(decide([provider('cursor', true)], [], true)).toEqual({
      kind: 'ready',
      provider: { id: 'cursor', name: 'Cursor' },
    });
  });

  it('goes by Console’s own check before the controller reports, as the setup dialog does', () => {
    expect(
      decide([], [provider('claude', true), provider('codex', false), provider('cursor', false)])
    ).toEqual({ kind: 'ready', provider: { id: 'claude', name: 'Claude Code' } });
  });
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function thisComputer(providers: MachineProvider[]): OwnedMachine {
  return { id: 'm-here', local: { kind: 'this-computer' }, providers } as unknown as OwnedMachine;
}

async function render(enabled: boolean) {
  const seen: unknown[] = [];
  function Probe() {
    seen.push(useBuddyStartHere('srv', enabled));
    return null;
  }
  const root = createRoot(document.createElement('div'));
  await act(async () =>
    root.render(
      createElement(QueryClientProvider, { client: new QueryClient() }, createElement(Probe))
    )
  );
  await act(async () => {});
  return { last: () => seen[seen.length - 1], unmount: () => act(() => root.unmount()) };
}

describe('useBuddyStartHere', () => {
  it('reads this computer’s report and starts Console’s own check', async () => {
    rpc.embeddedController.precheckProviders.mockClear();
    state.machines = [
      thisComputer([provider('claude', true), provider('codex', false), provider('cursor', false)]),
    ];
    const view = await render(true);
    expect(view.last()).toEqual({
      kind: 'ready',
      provider: { id: 'claude', name: 'Claude Code' },
    });
    expect(rpc.embeddedController.precheckProviders).toHaveBeenCalled();
    view.unmount();
  });

  it('asks nothing and offers none while not enabled', async () => {
    rpc.embeddedController.precheckProviders.mockClear();
    rpc.embeddedController.precheckedProviders.mockClear();
    state.machines = [];
    const view = await render(false);
    expect(view.last()).toEqual({ kind: 'none' });
    expect(rpc.embeddedController.precheckProviders).not.toHaveBeenCalled();
    expect(rpc.embeddedController.precheckedProviders).not.toHaveBeenCalled();
    view.unmount();
  });
});

describe('pendingBuddyTooltip', () => {
  it('asks to connect a provider only when none is ready here', () => {
    expect(pendingBuddyTooltip('switch-buddy-max', { kind: 'none' })).toBe(
      'switch-buddy-max — connect an AI provider to start it'
    );
    expect(
      pendingBuddyTooltip('switch-buddy-max', {
        kind: 'ready',
        provider: { id: 'claude', name: 'Claude Code' },
      })
    ).toBe('switch-buddy-max — not set up yet');
    expect(pendingBuddyTooltip('switch-buddy-max', { kind: 'checking' })).toBe(
      'switch-buddy-max — not set up yet'
    );
  });
});
