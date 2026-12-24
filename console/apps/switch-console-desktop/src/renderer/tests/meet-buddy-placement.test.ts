// @vitest-environment jsdom
/**
 * Getting started with switch-buddy, page for page as the dashboard's Get
 * started: where the server offers the person a Switch Cloud box, the
 * providers come under a This computer / Switch Cloud switch, starting on the
 * place with a provider ready. On the box, a login is given and held while the
 * box starts, then Setting up switch-buddy hands it over and makes buddy
 * there; on this computer, buddy asks the same, offering the providers
 * signed in here, and
 * Setting up switch-buddy turns this computer on and makes it here; and
 * someone who already has one is asked nothing: the first run ends.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as CloudBuddyMachineModule from '@renderer/features/switch-buddy/use-cloud-buddy-machine';
import type * as ThisComputerModule from '@renderer/features/switch-buddy/use-this-computer';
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
  agentsFresh: true,
  cloudMachines: undefined as CloudMachine[] | null | undefined,
  cloudMachinesError: null as unknown,
  cloudState: { kind: 'starting', line: 'Getting your cloud box ready…' } as unknown,
  cloudEnabled: [] as boolean[],
  cloudRetry: vi.fn(),
  cloudRefresh: vi.fn(),
  createBuddy: vi.fn(),
  turnOn: vi.fn(async () => {}),
  refetchCloudMachines: vi.fn(),
  switchCloud: true,
}));

vi.mock('@renderer/features/switch-buddy/use-this-computer', async (importOriginal) => ({
  ...(await importOriginal<typeof ThisComputerModule>()),
  useThisComputer: () => ({
    state: state.computer,
    // What the controller reports once it does, else what Console's own check found.
    providers: state.computer.kind === 'ready' ? state.computer.machine.providers : state.early,
    recheck: vi.fn(),
    retry: vi.fn(),
    turnOn: state.turnOn,
  }),
}));
vi.mock('@renderer/features/switch-buddy/create-buddy', () => ({
  createBuddy: state.createBuddy,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({
    data: state.agents,
    error: null,
    refetch: vi.fn(),
    isFetchedAfterMount: state.agents !== undefined && state.agentsFresh,
    isFetching: false,
  }),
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
    return { state: state.cloudState, retry: state.cloudRetry, refresh: state.cloudRefresh };
  },
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', async () => {
  const { allFeatureFlagsOff } = await import('@shared/core/feature-flags/feature-flags');
  return {
    useFeatureFlags: () => ({ ...allFeatureFlagsOff(), switch_cloud: state.switchCloud }),
  };
});
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    statusFor: () => ({ user: { name: 'Max Tam', email: null } }),
    serverById: () => ({ name: 'Acme', url: 'https://switch.example.com' }),
  },
}));
// buddy's frame, drawn plainly: which page, what buddy says, the card, and the buttons.
vi.mock('@renderer/features/onboarding/first-run-frame', () => {
  const frame = ({
    step,
    lines,
    actions,
    children,
  }: {
    step: string;
    lines: string[];
    actions: ReactNode;
    children: ReactNode;
  }) =>
    createElement(
      'div',
      { 'data-frame': step },
      lines.map((line) => createElement('p', { key: line, 'data-line': '' }, line)),
      createElement('main', null, children),
      createElement('footer', null, actions)
    );
  return {
    FirstRunFrame: frame,
    GetStartedWindowFrame: frame,
    FirstRunBackdrop: () => createElement('div', { 'data-backdrop': '' }),
  };
});
vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl: vi.fn() }));
vi.mock('@renderer/lib/components/agent-icon', () => ({
  AgentIcon: ({ id }: { id: string }) => createElement('span', { 'data-provider-icon': id }),
}));
const report = vi.hoisted(() => vi.fn());
vi.mock('@renderer/lib/telemetry/report', () => ({ report }));
const managedAgents = vi.hoisted(() => ({
  localClaudeUsesVertex: vi.fn(),
  machineSealingKey: vi.fn(),
  trustMachineSealingKey: vi.fn(),
  giveMachineLogin: vi.fn(),
  machineLoginOutcome: vi.fn(),
  startMachineBrowserSignIn: vi.fn(),
  machineBrowserSignIn: vi.fn(),
  sendMachineSignInCode: vi.fn(),
}));
vi.mock('@renderer/lib/ipc', () => ({
  rpc: { managedAgents, providers: { cancelLogin: vi.fn() } },
  events: { on: () => () => {} },
}));

const { MeetBuddyPage } = await import('@renderer/features/switch-buddy/meet-buddy-page');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
const onCreated = vi.fn();
const onSkip = vi.fn();
const onHasBuddy = vi.fn();
const FINGERPRINT = '6668 7aad f862 bd77 6c8f c18b 8e9f 8e20';
let client: QueryClient;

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
  state.agentsFresh = true;
  state.cloudMachines = undefined;
  state.cloudMachinesError = null;
  state.cloudState = { kind: 'starting', line: 'Getting your cloud box ready…' };
  state.cloudEnabled = [];
  state.cloudRetry.mockReset();
  state.cloudRefresh.mockReset();
  managedAgents.localClaudeUsesVertex.mockReset().mockResolvedValue(false);
  managedAgents.machineSealingKey
    .mockReset()
    .mockResolvedValue({ state: 'first-use', fingerprint: FINGERPRINT });
  managedAgents.trustMachineSealingKey.mockReset();
  managedAgents.giveMachineLogin.mockReset().mockResolvedValue({ operationId: 'op-1' });
  managedAgents.machineLoginOutcome.mockReset().mockResolvedValue({ state: 'succeeded' });
  managedAgents.startMachineBrowserSignIn.mockReset().mockResolvedValue({ operationId: 'si-1' });
  managedAgents.machineBrowserSignIn.mockReset().mockResolvedValue({
    state: 'open',
    url: 'https://claude.example.com/sign-in',
    userCode: null,
    needsCode: true,
  });
  managedAgents.sendMachineSignInCode.mockReset();
  state.createBuddy.mockReset();
  state.turnOn.mockClear();
  state.refetchCloudMachines.mockReset();
  state.switchCloud = true;
  onCreated.mockReset();
  onSkip.mockReset();
  onHasBuddy.mockReset();
  report.mockReset();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
});

async function render(cloudOffered: boolean) {
  await act(async () =>
    root.render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(MeetBuddyPage, {
          serverId: 'srv-1',
          workspaceId: 'ws-1',
          cloudOffered,
          onCreated: (agent: { agentId: string; name: string }) => onCreated(agent),
          onSkip: () => onSkip(),
          onHasBuddy: () => onHasBuddy(),
          onSetupOpened: vi.fn(),
        })
      )
    )
  );
  await settle();
}

/** Lets queries answer and what follows render: their results are handed on by timers too. */
async function settle() {
  for (let i = 0; i < 5; i++)
    await act(async () => {
      if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
      else await new Promise((resolve) => setTimeout(resolve, 0));
    });
}

/** buddy's lines, as on screen. */
function lines(): string[] {
  return [...container.querySelectorAll('[data-line]')].map((line) => line.textContent ?? '');
}

/** The provider card named `name`, with where it stands. */
function card(name: string): HTMLButtonElement {
  const found = [...container.querySelectorAll<HTMLButtonElement>('li > button')].find((b) =>
    b.textContent?.startsWith(name)
  );
  if (!found) throw new Error(`No card "${name}" in: ${container.textContent}`);
  return found;
}

async function type(label: string, value: string) {
  const input = container.querySelector<HTMLInputElement>(`input[placeholder="${label}"]`);
  if (!input) throw new Error(`No field "${label}"`);
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function wait(ms: number) {
  await act(async () => await new Promise((resolve) => setTimeout(resolve, ms)));
  await settle();
}

function buttons(): string[] {
  return [...container.querySelectorAll('button')]
    .filter((b) => !b.closest('h2'))
    .map((b) => b.textContent ?? '');
}

async function click(text: string) {
  const found = [...container.querySelectorAll('button')].find((b) =>
    b.textContent?.startsWith(text)
  );
  if (!found) throw new Error(`No button "${text}" in: ${container.textContent}`);
  await act(async () => found.click());
  await settle();
}

/** The place the location switch is on, or null where there is no switch. */
function place(): string | null {
  const placeSwitch = container.querySelector('[data-testid="run-place-switch"]');
  if (!placeSwitch) return null;
  return placeSwitch.querySelector('[aria-pressed="true"]')?.textContent ?? '';
}

/** Nothing signed in on this computer, so the switch starts on the cloud box. */
function nothingReadyHere() {
  state.early = [signedOut('claude'), signedOut('codex')];
}

/** The page on screen, as buddy's frame names its step. */
function frame(): string | null {
  return container.querySelector('[data-frame]')?.getAttribute('data-frame') ?? null;
}

const ASK = 'To start things off, let’s set up an AI provider for me!';

describe('getting started on Switch Cloud', () => {
  beforeEach(nothingReadyHere);

  it('opens on Set up an AI provider for the box when nothing is signed in here, with the switch', async () => {
    state.cloudMachines = [];
    await render(true);

    expect(frame()).toBe('providers');
    expect(lines()).toEqual([ASK]);
    expect(container.textContent).not.toContain('starts with no AI logins');
    expect(place()).toBe('Switch Cloud');
    // Picked while the box still starts: every cloud box installs these.
    expect(card('Claude Code').textContent).toContain('Not signed in');
    expect(card('Claude Code').disabled).toBe(false);
    // Neither Console's old opening nor this computer's setup.
    expect(container.textContent).not.toContain('Your first AI assistant in Switch Rooms');
    expect(container.textContent).not.toContain('Switch Console needs your OK');
    expect(buttons()).toContain('This computer');
    // The first page: nothing to go back to.
    expect(buttons()).toContain('Skip for now');
    expect(buttons()).not.toContain('Back');
    expect(state.cloudEnabled.at(-1)).toBe(true);
  });

  it('starts with the sign-in the box already has, sets itself up there, then opens', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(true);

    expect(card('Claude Code').textContent).toContain('Signed in on Switch Cloud');
    await act(async () => card('Claude Code').click());
    expect(container.textContent).toContain('Use the Claude Code sign-in it already has');
    await click('Start with Claude Code');

    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'box-1', provider: 'claude' })
    );
    expect(managedAgents.giveMachineLogin).not.toHaveBeenCalled();
    expect(frame()).toBe('ready');
    expect(lines()).toEqual(['Everything is set up, let’s start!']);
    expect(onCreated).not.toHaveBeenCalled();
    await wait(1500);
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    expect(state.turnOn).not.toHaveBeenCalled();
  });

  it('holds a login given while the box starts, gives it once the box is up, then makes buddy', async () => {
    state.cloudMachines = [];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(true);

    await act(async () => card('Claude Code').click());
    // Alone above its login, with a way back to them all.
    expect(buttons()).toContain('All providers');
    expect(() => card('Codex')).toThrow();
    await click('API key');
    expect(container.textContent).toContain(
      'It is encrypted here, on this computer, for your Switch Cloud box alone: Switch only passes it on.'
    );
    await type('API key', 'sk-ant-test');
    await click('Start with Claude Code');

    expect(frame()).toBe('setup');
    expect(lines()).toEqual([
      'Great choice! I’m setting myself up on Switch Cloud with Claude Code.',
    ]);
    expect(container.textContent).toContain('Getting Switch Cloud ready');
    expect(container.textContent).toContain('Connecting Claude Code');
    expect(container.textContent).toContain('Finalizing your buddy');
    expect(container.textContent).toContain('Getting your cloud box ready…');
    // Held: nothing is sent before the box is up.
    expect(managedAgents.giveMachineLogin).not.toHaveBeenCalled();

    state.cloudState = { kind: 'ready', machine: box(signedOut('claude')) };
    await render(true);
    expect(managedAgents.machineSealingKey).toHaveBeenCalledWith({
      serverId: 'srv-1',
      machineId: 'box-1',
    });
    expect(managedAgents.giveMachineLogin).toHaveBeenCalledWith({
      serverId: 'srv-1',
      machineId: 'box-1',
      provider: 'claude',
      login: { source: 'typed', kind: 'api-key', credential: 'sk-ant-test' },
      fingerprint: FINGERPRINT,
    });
    await wait(1600);
    expect(managedAgents.machineLoginOutcome).toHaveBeenCalled();
    expect(state.cloudRefresh).toHaveBeenCalled();
    expect(state.createBuddy).not.toHaveBeenCalled();

    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    await render(true);
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'box-1', provider: 'claude' })
    );
  });

  it('asks for buddy’s own browser sign-in once the box is up', async () => {
    state.cloudMachines = [];
    await render(true);

    await act(async () => card('Claude Code').click());
    expect(container.textContent).toContain('Sign in with your Claude account');
    await click('Sign in with Claude');
    expect(lines()).toContain(
      'Waiting for Switch Cloud to start… I’ll open the sign-in here once it’s up.'
    );
    expect(managedAgents.startMachineBrowserSignIn).not.toHaveBeenCalled();

    state.cloudState = { kind: 'ready', machine: box(signedOut('claude')) };
    await render(true);
    expect(managedAgents.startMachineBrowserSignIn).toHaveBeenCalledWith({
      serverId: 'srv-1',
      machineId: 'box-1',
      provider: 'claude',
    });
    await wait(1600);
    expect(lines()).toContain('Your turn: sign in with your Claude account.');
    expect(managedAgents.giveMachineLogin).not.toHaveBeenCalled();
  });

  it('goes back to the provider with why when the box turns the login down', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(signedOut('claude')) };
    managedAgents.machineLoginOutcome.mockResolvedValue({
      state: 'failed',
      message: 'Your cloud box could not sign in with that login.',
    });
    await render(true);

    await act(async () => card('Claude Code').click());
    await click('API key');
    await type('API key', 'sk-ant-wrong');
    await click('Start with Claude Code');
    await wait(1600);

    expect(frame()).toBe('providers');
    expect(lines()).toEqual([ASK]);
    expect(buttons()).toContain('All providers');
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'could not sign in with that login'
    );
    expect(state.createBuddy).not.toHaveBeenCalled();
  });

  it('goes back from setting up to the providers', async () => {
    state.cloudMachines = [];
    await render(true);
    await act(async () => card('Claude Code').click());
    await click('Sign in with Claude');

    await click('Back');
    expect(frame()).toBe('providers');
    expect(lines()).toEqual([ASK]);
  });

  it('says why the box failed under the providers, with Try again, and the switch', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'failed', error: 'Your cloud box did not start.', retryable: true };
    await render(true);

    expect(frame()).toBe('providers');
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      'Your cloud box did not start.'
    );
    expect(place()).toBe('Switch Cloud');
    await click('Try again');
    expect(state.cloudRetry).toHaveBeenCalledTimes(1);
    expect(state.createBuddy).not.toHaveBeenCalled();
  });

  it('offers no Try again for a box an administrator stopped', async () => {
    state.cloudMachines = [];
    state.cloudState = {
      kind: 'failed',
      error: 'A Switch administrator stopped your cloud box. Contact them to have it released.',
      retryable: false,
    };
    await render(true);
    expect(buttons()).not.toContain('Try again');
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('administrator');
  });

  it('says the box limit as a limit on Meet switch-buddy, with the switch as the way on', async () => {
    state.cloudMachines = [];
    state.cloudState = {
      kind: 'full',
      notice: {
        title: 'You’ve reached your cloud box limit',
        line: 'You have a cloud box in as many workspaces as you may.',
      },
    };
    await render(true);

    expect(frame()).toBe('meet');
    expect(container.querySelector('[role="status"]')?.textContent).toContain(
      'You’ve reached your cloud box limit'
    );
    expect(place()).toBe('Switch Cloud');
    expect(container.querySelector('[role="alert"]')).toBeNull();
    await click('This computer');
    expect(state.cloudEnabled.at(-1)).toBe(false);
  });

  it('starts on this computer when a provider is signed in here, and switches to the box and back', async () => {
    state.early = [ready('claude'), signedOut('codex')];
    state.cloudMachines = [];
    await render(true);

    expect(place()).toBe('This computer');
    expect(state.cloudEnabled.at(-1)).toBe(false);
    // buddy says what it says on the box, not the Meet switch-buddy lines.
    expect(frame()).toBe('providers');
    expect(lines()).toEqual([ASK]);
    expect(container.textContent).not.toContain('needs your OK');

    await click('Switch Cloud');
    expect(place()).toBe('Switch Cloud');
    expect(state.cloudEnabled.at(-1)).toBe(true);
    expect(card('Claude Code').textContent).toContain('Not signed in');
    await click('This computer');
    expect(place()).toBe('This computer');
    expect(state.cloudEnabled.at(-1)).toBe(false);

    expect(state.turnOn).not.toHaveBeenCalled();
    await click('Claude Code');
    expect(container.textContent).not.toContain('Let Switch run agents on this computer?');
    expect(state.turnOn).toHaveBeenCalledTimes(1);
    expect(frame()).toBe('setup');
    expect(lines()).toEqual([
      'Great choice! I’m setting myself up on this computer with Claude Code.',
    ]);
    expect(container.textContent).toContain('Getting your device ready');
  });

  it('runs on this computer, with no switch, when the server has no cloud boxes for this person', async () => {
    state.early = [ready('claude'), signedOut('codex')];
    state.cloudMachines = null;
    await render(true);

    expect(state.cloudEnabled.at(-1)).toBe(false);
    expect(place()).toBeNull();
    expect(frame()).toBe('providers');
    expect(buttons()).toEqual([
      'Claude CodeSigned in on this computer',
      'use other providers',
      'Skip for now',
    ]);
  });

  it('says so when it could not ask, rather than guessing', async () => {
    state.cloudMachinesError = new Error('Switch Cloud could not be reached.');
    await render(true);

    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      'Switch Cloud could not be reached.'
    );
    await click('Try again');
    expect(state.refetchCloudMachines).toHaveBeenCalledTimes(1);
    expect(place()).toBe('Switch Cloud');
  });
});

describe('getting started once on the cloud box', () => {
  beforeEach(nothingReadyHere);

  it('stays on the box when a later answer says no box can be had, or fails', async () => {
    state.cloudMachines = [];
    await render(true);
    expect(state.cloudEnabled.at(-1)).toBe(true);

    state.cloudMachines = null;
    await render(true);
    expect(state.cloudEnabled.at(-1)).toBe(true);
    expect(place()).toBe('Switch Cloud');

    state.cloudMachines = undefined;
    state.cloudMachinesError = new Error('Switch Cloud could not be reached.');
    await render(true);
    expect(state.cloudEnabled.at(-1)).toBe(true);
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('moves to this computer only when the person picks it', async () => {
    state.cloudMachines = [];
    await render(true);
    state.cloudMachines = null;
    await render(true);

    await click('This computer');
    expect(state.cloudEnabled.at(-1)).toBe(false);
    await click('Switch Cloud');
    expect(state.cloudEnabled.at(-1)).toBe(true);
    expect(frame()).toBe('providers');
  });
});

describe('a box that has not said which AI providers it has', () => {
  beforeEach(nothingReadyHere);

  it('is said after a while as buddy sets up, with Try again', async () => {
    vi.useFakeTimers();
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box() };
    await render(true);
    await act(async () => card('Claude Code').click());
    await click('Sign in with Claude');
    expect(container.querySelector('[role="alert"]')).toBeNull();

    await act(async () => vi.advanceTimersByTime(45_000));
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      'Switch Cloud is online but has not said which AI providers it has. It may still be starting them.'
    );
    state.cloudRefresh.mockClear();
    await click('Try again');
    expect(state.cloudRefresh).toHaveBeenCalled();
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });
});

describe('getting started on a self-hosted server with cloud boxes', () => {
  beforeEach(nothingReadyHere);

  it('does not call the box Switch Cloud', async () => {
    state.switchCloud = false;
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    await render(true);
    expect(place()).toBe('Cloud box');
    expect(card('Claude Code').textContent).toContain('Signed in on your cloud box');

    await act(async () => card('Claude Code').click());
    state.createBuddy.mockReturnValue(new Promise(() => {}));
    await click('Start with Claude Code');
    expect(lines()).toContain(
      'Great choice! I’m setting myself up on your cloud box with Claude Code.'
    );
    expect(container.textContent).toContain('Getting your cloud box ready');
    expect(container.textContent).not.toContain('Switch Cloud');

    await act(async () => root.render(createElement('div')));
    await render(true);
    await click('This computer');
    expect(place()).toBe('This computer');
    expect(buttons()).toContain('Cloud box');
    expect(container.textContent).not.toContain('Switch Cloud');
  });
});

describe('getting started on this computer', () => {
  it('asks for a provider as on the box, offering those signed in here, on a server without cloud agents', async () => {
    await render(false);

    expect(state.cloudEnabled.every((enabled) => !enabled)).toBe(true);
    expect(frame()).toBe('providers');
    expect(lines()).toEqual([ASK]);
    expect(buttons()).toEqual([
      'Claude CodeSigned in on this computer',
      'use other providers',
      'Skip for now',
    ]);
    // No other place to offer.
    expect(container.textContent).not.toContain('instead');
  });

  it('sets itself up here with a provider signed in here, then opens', async () => {
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [ready('claude'), signedOut('codex')] },
    };
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(false);

    await click('Claude Code');
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'm-1', provider: 'claude' })
    );
    expect(frame()).toBe('ready');
    expect(lines()).toEqual(['Everything is set up, let’s start!']);
    await wait(1500);
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    expect(state.turnOn).not.toHaveBeenCalled();
  });

  it('keeps setting up the buddy it is making when it turns up among the agents early', async () => {
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [ready('claude'), signedOut('codex')] },
    };
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(false);
    await click('Claude Code');
    expect(frame()).toBe('ready');

    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-max-tam' }];
    await render(false);

    expect(onHasBuddy).not.toHaveBeenCalled();
    expect(frame()).toBe('ready');
    await wait(1500);
    expect(onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    expect(onHasBuddy).not.toHaveBeenCalled();
  });

  it('turns this computer on as buddy starts, waits for it, then makes buddy on it', async () => {
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(false);
    await click('Claude Code');
    expect(state.turnOn).toHaveBeenCalledTimes(1);
    state.computer = { kind: 'starting' };
    await render(false);
    expect(frame()).toBe('setup');
    expect(container.textContent).toContain('Getting this computer ready to run switch-buddy…');
    expect(state.createBuddy).not.toHaveBeenCalled();

    state.computer = { kind: 'ready', machine: { id: 'm-1', providers: [ready('claude')] } };
    await render(false);
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'm-1', provider: 'claude' })
    );
  });

  it('goes back to the providers with why when the provider is not signed in here after all', async () => {
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [ready('claude'), signedOut('codex')] },
    };
    await render(false);
    // Signed out since: the tile stays as it was first offered.
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [signedOut('claude'), signedOut('codex')] },
    };
    await render(false);
    await click('Claude Code');

    expect(frame()).toBe('providers');
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      'Claude Code is no longer signed in on this computer. Sign in again.'
    );
    expect(state.createBuddy).not.toHaveBeenCalled();
  });

  it('makes buddy anyway once this computer has been checking the provider too long', async () => {
    vi.useFakeTimers();
    state.createBuddy.mockReturnValue(new Promise(() => {}));
    await render(false);
    await click('Claude Code');
    const checking: Reported = { ...signedOut('claude'), problem: 'login not checked yet' };
    state.computer = { kind: 'ready', machine: { id: 'm-1', providers: [checking] } };
    await render(false);
    expect(frame()).toBe('setup');
    expect(state.createBuddy).not.toHaveBeenCalled();

    await act(async () => vi.advanceTimersByTime(45_000));
    await settle();
    expect(state.createBuddy).toHaveBeenCalledWith(
      expect.objectContaining({ machineId: 'm-1', provider: 'claude' })
    );
  });

  it('opens the other providers a page further, as found here, with Back', async () => {
    await render(false);
    await click('use other providers');

    expect(frame()).toBe('providers');
    expect(lines()).toEqual([ASK]);
    expect(container.textContent).toContain('Pick an AI provider to power switch-buddy:');
    expect(container.textContent).not.toContain('needs your OK');
    // What was found on the page before stands, rather than being checked again.
    expect(card('Claude Code').textContent).toContain('Signed in on this computer');
    expect(card('OpenAI Codex').textContent).toContain('Not signed in');
    expect(buttons()).toContain('Skip for now');
    await click('Back');
    expect(buttons()).toContain('use other providers');
  });

  it('offers to set one up, or skip, when none is signed in here', async () => {
    vi.useFakeTimers();
    state.early = null;
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [signedOut('claude'), signedOut('codex')] },
    };
    await render(false);
    // The providers this computer has not reported are waited on, for a while.
    expect(container.textContent).toContain('Checking AI providers');
    await act(async () => vi.advanceTimersByTime(45_000));
    await settle();
    expect(buttons()).toEqual(['Set up AI provider', 'Skip for now']);
  });
});

describe('someone who already has a buddy', () => {
  it('is asked nothing, and the first run ends for the app, wherever it would run', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-max' }];
    state.cloudMachines = [];
    for (const cloudOffered of [true, false]) {
      onHasBuddy.mockReset();
      report.mockReset();
      await act(async () => root.unmount());
      root = createRoot(container);
      await render(cloudOffered);
      // The backdrop alone holds until the app is drawn: no buddy lines, no buttons.
      expect(container.querySelector('[data-backdrop]')).not.toBeNull();
      expect(frame()).toBeNull();
      expect(buttons()).toEqual([]);
      expect(onHasBuddy).toHaveBeenCalledTimes(1);
      expect(onSkip).not.toHaveBeenCalled();
      expect(onCreated).not.toHaveBeenCalled();
      expect(report.mock.calls.filter(([event]) => event === 'buddy_step')).toEqual([
        ['buddy_step', expect.objectContaining({ action: 'opened_existing' }), 'srv-1'],
      ]);
    }
    // No box is claimed for a buddy that exists.
    expect(state.cloudEnabled.every((enabled) => !enabled)).toBe(true);
  });

  it('ends the first run once, however often the page draws again', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-max' }];
    state.cloudMachines = [];
    await render(true);
    await render(true);
    expect(onHasBuddy).toHaveBeenCalledTimes(1);
  });

  it('is offered nothing while only a list read before the page is known', async () => {
    // Read for the workspace main had before the first run picked one: no buddy in it yet.
    state.agents = [];
    state.agentsFresh = false;
    state.cloudMachines = [];
    await render(true);

    expect(container.querySelector('[data-backdrop]')).not.toBeNull();
    expect(frame()).toBeNull();
    expect(buttons()).toEqual([]);
  });

  it('is offered nothing until their agents are known', async () => {
    state.agents = undefined;
    state.cloudMachines = [];
    state.computer = { kind: 'failed', error: 'This computer could not be set up.' };
    await render(true);

    expect(container.querySelector('[data-backdrop]')).not.toBeNull();
    expect(buttons()).toEqual([]);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(state.cloudEnabled.every((enabled) => !enabled)).toBe(true);
  });
});
