// @vitest-environment jsdom
/**
 * Where Meet switch-buddy puts the buddy: on the person's Switch Cloud box
 * where the server offers them one, with this computer as the other choice;
 * on this computer everywhere else; and nothing to pick but Open switch-buddy
 * for someone who already has one.
 */
import { act, createElement, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as CloudBuddyMachineModule from '@renderer/features/switch-buddy/use-cloud-buddy-machine';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';

type Reported = {
  provider: string;
  ready: boolean;
  problem: string | null;
  detail: null;
  loginHelps: boolean;
};

const state = vi.hoisted(() => ({
  computer: { kind: 'off' } as
    | { kind: 'off' }
    | { kind: 'starting' }
    | { kind: 'ready'; machine: { id: string; providers: Reported[] } }
    | { kind: 'failed'; error: string },
  early: null as Reported[] | null,
  agents: [] as { agentId: string; name: string }[] | undefined,
  cloudMachines: undefined as CloudMachine[] | null | undefined,
  cloudMachinesError: null as unknown,
  cloudState: { kind: 'starting', line: 'Getting your cloud box ready…' } as unknown,
  cloudEnabled: [] as boolean[],
  cloudRetry: vi.fn(),
  createBuddy: vi.fn(),
  turnOn: vi.fn(async () => {}),
  refetchCloudMachines: vi.fn(),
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
  useManagedAgents: () => ({ data: state.agents, error: null, refetch: vi.fn() }),
}));
vi.mock('@renderer/features/cloud-agents/use-cloud-agents', () => ({
  useCloudMachines: (serverId: string | null) => ({
    data: serverId === null ? undefined : state.cloudMachines,
    error: serverId === null ? null : state.cloudMachinesError,
    refetch: state.refetchCloudMachines,
  }),
}));
vi.mock('@renderer/features/switch-buddy/use-cloud-buddy-machine', async (importOriginal) => ({
  ...(await importOriginal<typeof CloudBuddyMachineModule>()),
  useCloudBuddyMachine: ({ enabled }: { enabled: boolean }) => {
    state.cloudEnabled.push(enabled);
    return { state: state.cloudState, retry: state.cloudRetry };
  },
}));
vi.mock('@renderer/features/locations/components/add-agent-modal/machine-provider-picker', () => ({
  MachineProviderPicker: ({
    machine,
    onChange,
  }: {
    machine: OwnedMachine;
    onChange: (id: string) => void;
  }) =>
    createElement(
      'div',
      { 'data-picker': machine.id },
      machine.providers.map((provider) =>
        createElement(
          'button',
          { key: provider.provider, type: 'button', onClick: () => onChange(provider.provider) },
          `pick ${provider.provider}`
        )
      )
    ),
}));
vi.mock('@renderer/features/settings/use-app-settings-key', () => ({
  useAppSettingsKey: () => ({ value: undefined }),
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', async () => {
  const { allFeatureFlagsOff } = await import('@shared/core/feature-flags/feature-flags');
  return { useFeatureFlags: () => allFeatureFlagsOff() };
});
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    statusFor: () => ({ user: { name: 'Max Tam', email: null } }),
    serverById: () => ({ name: 'Acme', url: 'https://switch.example.com' }),
  },
}));
vi.mock('@switch-console/chat-ui/components/meet-buddy-intro', () => ({
  MeetBuddyIntro: ({ after }: { after: ReactNode }) => createElement('div', null, after),
}));
vi.mock('@renderer/lib/components/agent-icon', () => ({
  AgentIcon: ({ id }: { id: string }) => createElement('span', { 'data-provider-icon': id }),
}));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: vi.fn() }));
vi.mock('@renderer/lib/ipc', () => ({ rpc: {}, events: { on: () => () => {} } }));

const { MeetBuddyPage } = await import('@renderer/features/switch-buddy/meet-buddy-page');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
const onCreated = vi.fn();

const ready = (provider: string): Reported => ({
  provider,
  ready: true,
  problem: null,
  detail: null,
  loginHelps: true,
});
const signedOut = (provider: string): Reported => ({
  provider,
  ready: false,
  problem: 'not signed in',
  detail: null,
  loginHelps: true,
});

function box(...providers: Reported[]): OwnedMachine {
  return {
    id: 'box-1',
    name: 'Switch Cloud',
    kind: 'ec2',
    state: 'online',
    providers,
    acceptsLogins: true,
    browserSignIn: true,
    cloud: true,
    workspacesDir: null,
    os: 'linux',
    lastSeenAt: null,
    local: null,
  };
}

beforeEach(() => {
  state.computer = { kind: 'off' };
  state.early = [ready('claude'), signedOut('codex')];
  state.agents = [];
  state.cloudMachines = undefined;
  state.cloudMachinesError = null;
  state.cloudState = { kind: 'starting', line: 'Getting your cloud box ready…' };
  state.cloudEnabled = [];
  state.cloudRetry.mockReset();
  state.createBuddy.mockReset();
  state.turnOn.mockClear();
  state.refetchCloudMachines.mockReset();
  onCreated.mockReset();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

async function render(cloudOffered: boolean) {
  await act(async () =>
    root.render(
      createElement(MeetBuddyPage, {
        serverId: 'srv-1',
        workspaceId: 'ws-1',
        cloudOffered,
        onCreated: (agent: { agentId: string; name: string }) => onCreated(agent),
        onSkip: vi.fn(),
        onSetupOpened: vi.fn(),
      })
    )
  );
}

function buttons(): string[] {
  return [...container.querySelectorAll('button')]
    .filter((b) => !b.closest('h2'))
    .map((b) => b.textContent ?? '');
}

function click(text: string) {
  const found = [...container.querySelectorAll('button')].find((b) =>
    b.textContent?.startsWith(text)
  );
  if (!found) throw new Error(`No button "${text}" in: ${container.textContent}`);
  return act(async () => found.click());
}

describe('Meet switch-buddy on Switch Cloud', () => {
  it('puts the buddy on the cloud box by default, saying how far it is', async () => {
    state.cloudMachines = [];
    await render(true);

    expect(container.textContent).toContain('Getting your cloud box ready…');
    expect(container.textContent).toContain('switch-buddy runs on your own Switch Cloud box');
    // None of this computer's setup is asked for on the way.
    expect(container.textContent).not.toContain('managed agents');
    expect(container.textContent).not.toContain('Switch Console needs your OK');
    expect(buttons()).toEqual(['Run switch-buddy on this computer instead']);
    expect(state.cloudEnabled.at(-1)).toBe(true);
  });

  it('creates the buddy on the box with a provider signed in there', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(true);

    expect(buttons()).toContain('Claude CodeSigned in on Switch Cloud');
    await click('Claude Code');

    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'box-1', provider: 'claude' })
    );
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    expect(state.turnOn).not.toHaveBeenCalled();
  });

  it('asks for a provider on the box when none is signed in there, and starts once one is', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(signedOut('claude')) };
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(true);

    expect(container.textContent).toContain('can’t use the sign-ins on this computer');
    await click('pick claude');
    const startButton = () =>
      [...container.querySelectorAll('button')].find((b) =>
        b.textContent?.startsWith('Start switch-buddy')
      )!;
    // Not signed in there yet: nothing to start with.
    expect(startButton().disabled).toBe(true);

    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    await render(true);
    expect(startButton().textContent).toBe('Start switch-buddy with Claude Code');
    await act(async () => startButton().click());
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'box-1', provider: 'claude' })
    );
  });

  it('says why the box failed, with Try again', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'failed', error: 'Your cloud box did not start.', retryable: true };
    await render(true);

    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      'Your cloud box did not start.'
    );
    await click('Try again');
    expect(state.cloudRetry).toHaveBeenCalledTimes(1);
    expect(state.createBuddy).not.toHaveBeenCalled();
  });

  it('runs it on this computer instead when asked, in plain words, and can go back', async () => {
    state.cloudMachines = [];
    await render(true);

    await click('Run switch-buddy on this computer instead');
    expect(state.cloudEnabled.at(-1)).toBe(false);
    expect(container.textContent).toContain(
      'Switch Console needs your OK to let Switch start agents on this computer while Console is open'
    );
    expect(container.textContent).not.toContain('managed agents');

    await click('Claude Code');
    expect(container.textContent).toContain('Let Switch run agents on this computer?');
    expect(container.textContent).toContain(
      'Acme (switch.example.com) will be able to start, change and stop agents on this computer while Switch Console is open'
    );
    await click('Allow and start');
    expect(state.turnOn).toHaveBeenCalledTimes(1);

    expect(buttons()).toContain('Run switch-buddy on Switch Cloud instead');
  });

  it('runs on this computer when the server has no cloud boxes for this person', async () => {
    state.cloudMachines = null;
    await render(true);

    expect(state.cloudEnabled.at(-1)).toBe(false);
    expect(buttons()).toContain('Run switch-buddy on this computer');
    expect(buttons().some((label) => label.includes('instead'))).toBe(false);
  });

  it('says so when it could not ask, rather than guessing', async () => {
    state.cloudMachinesError = new Error('Switch Cloud could not be reached.');
    await render(true);

    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'Switch Cloud could not be reached.'
    );
    await click('Try again');
    expect(state.refetchCloudMachines).toHaveBeenCalledTimes(1);
    expect(buttons()).toContain('Run switch-buddy on this computer instead');
  });
});

describe('Meet switch-buddy elsewhere', () => {
  it('runs on this computer on a server without cloud agents, as before', async () => {
    state.cloudMachines = [];
    await render(false);

    expect(state.cloudEnabled.every((enabled) => !enabled)).toBe(true);
    expect(buttons()).toEqual([
      'Claude CodeSigned in locally',
      'use other providers',
      'Run switch-buddy on this computer',
    ]);
  });
});

describe('someone who already has a buddy', () => {
  it('is offered to open it and nothing else, wherever it would run', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-max' }];
    state.cloudMachines = [];
    for (const cloudOffered of [true, false]) {
      await render(cloudOffered);
      expect(buttons()).toEqual(['Open switch-buddy']);
      expect(container.querySelector('[role="alert"]')).toBeNull();
    }
    // No box is claimed for a buddy that exists.
    expect(state.cloudEnabled.every((enabled) => !enabled)).toBe(true);
  });

  it('is offered nothing to pick until their agents are known', async () => {
    state.agents = undefined;
    state.cloudMachines = [];
    state.computer = { kind: 'failed', error: 'This computer could not be set up.' };
    await render(true);

    expect(container.textContent).toContain('Checking AI providers');
    expect(buttons()).toEqual([]);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(state.cloudEnabled.every((enabled) => !enabled)).toBe(true);
  });
});
