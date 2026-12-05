/**
 * Getting started with switch-buddy as the window draws it, page for page as
 * the web dashboard's Get started: each case renders the real pages, in
 * buddy's real frame, against a mocked server, asserts what the person sees,
 * and saves a screenshot of the window under the app's gitignored
 * `build/acceptance/get-started/` for comparing with the dashboard's.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';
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

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
  // Drawn at rest, as with reduced motion: the screenshots catch each page settled.
  // Motion reads the setting once per page load, so it is asked for first.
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

const state = vi.hoisted(() => ({
  computer: { kind: 'off' } as unknown,
  early: null as unknown,
  agents: [] as { agentId: string; name: string }[] | undefined,
  cloudMachines: undefined as CloudMachine[] | null | undefined,
  cloudState: { kind: 'starting', line: 'Getting your cloud box ready…' } as unknown,
  createBuddy: vi.fn(),
}));

vi.mock('@renderer/features/switch-buddy/use-this-computer', () => ({
  useThisComputer: () => ({
    state: state.computer,
    recheck: vi.fn(),
    earlyProviders: state.early,
    retry: vi.fn(),
    turnOn: vi.fn(async () => {}),
  }),
}));
vi.mock('@renderer/features/switch-buddy/create-buddy', () => ({
  createBuddy: state.createBuddy,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  MANAGED_AGENTS_KEY: 'managed-agents',
  useManagedAgents: () => ({ data: state.agents, error: null, refetch: vi.fn() }),
}));
vi.mock('@renderer/features/cloud-agents/use-cloud-agents', () => ({
  useCloudMachines: (serverId: string | null) => ({
    data: serverId === null ? undefined : state.cloudMachines,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock('@renderer/features/switch-buddy/use-cloud-buddy-machine', async (importOriginal) => ({
  ...(await importOriginal<typeof CloudBuddyMachineModule>()),
  useCloudBuddyMachine: () => ({ state: state.cloudState, retry: vi.fn(), refresh: vi.fn() }),
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', async () => {
  const { allFeatureFlagsOff } = await import('@shared/core/feature-flags/feature-flags');
  return { useFeatureFlags: () => ({ ...allFeatureFlagsOff(), switch_cloud: true }) };
});
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    statusFor: () => ({ user: { name: 'Louis Amaudruz', email: null } }),
    serverById: () => ({ name: 'Switch Cloud', url: 'https://cloud.example.com' }),
  },
}));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: vi.fn() }));
vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({
    theme: null,
    setTheme: () => {},
    toggleTheme: () => {},
    effectiveTheme: 'emlight',
  }),
}));
// The providers' own artwork, as Console's plugins carry it, for the icons on the cards.
const PLUGINS = '../../../../../../packages/plugins/src/agents/impl';
vi.mock('@renderer/lib/ipc', async () => ({
  rpc: {
    managedAgents: {
      localClaudeUsesVertex: vi.fn(async () => false),
      machineSealingKey: vi.fn(async () => ({ state: 'first-use', fingerprint: 'ab cd' })),
      trustMachineSealingKey: vi.fn(),
      giveMachineLogin: vi.fn(async () => ({ operationId: 'op-1' })),
      machineLoginOutcome: vi.fn(async () => ({ state: 'pending' })),
      startMachineBrowserSignIn: vi.fn(async () => ({ operationId: 'si-1' })),
      machineBrowserSignIn: vi.fn(async () => ({ state: 'starting' })),
      sendMachineSignInCode: vi.fn(),
    },
    providers: {
      cancelLogin: vi.fn(),
      list: async () =>
        Promise.all(
          ['claude', 'codex', 'opencode', 'cursor', 'antigravity'].map(async (id) => ({
            id,
            icon: (
              (await import(/* @vite-ignore */ `${PLUGINS}/${id}/icon.ts`)) as { icon: unknown }
            ).icon,
          }))
        ),
    },
  },
  events: { on: () => () => {} },
}));

import { MeetBuddyPage } from '@renderer/features/switch-buddy/meet-buddy-page';
import '@renderer/index.css';

const SHOTS = '../../../../build/acceptance/get-started';

let container: HTMLDivElement | null = null;
let root: Root | null = null;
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

beforeEach(async () => {
  await page.viewport(1280, 900);
  state.computer = { kind: 'off' };
  state.early = [ready('claude'), ready('codex')];
  state.agents = [];
  state.cloudMachines = undefined;
  state.cloudState = { kind: 'starting', line: 'Getting your cloud box ready…' };
  state.createBuddy.mockReset().mockReturnValue(new Promise(() => {}));
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(cloudOffered: boolean) {
  if (!root) {
    container = document.createElement('div');
    container.style.height = '100vh';
    document.body.style.margin = '0';
    document.body.appendChild(container);
    root = createRoot(container);
  }
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <MeetBuddyPage
          serverId="srv-1"
          workspaceId="ws-1"
          cloudOffered={cloudOffered}
          onCreated={() => {}}
          onSkip={() => {}}
          onSetupOpened={() => {}}
        />
      </QueryClientProvider>
    )
  );
  await settle();
}

async function settle(): Promise<void> {
  for (let i = 0; i < 20; i++) await act(async () => await Promise.resolve());
  await act(async () => await new Promise((resolve) => setTimeout(resolve, 50)));
}

/** A button's words, leaving out the titles inside its provider icon. */
function label(button: HTMLButtonElement): string {
  const copy = button.cloneNode(true) as HTMLButtonElement;
  for (const icon of copy.querySelectorAll('svg, img, [role="img"]')) icon.remove();
  return copy.textContent ?? '';
}

async function click(text: string) {
  const found = [...container!.querySelectorAll('button')].find((b) => label(b).startsWith(text));
  if (!found) throw new Error(`No button "${text}" in: ${container!.textContent}`);
  await act(async () => found.click());
  await settle();
}

/** Waits for the providers' icons, which load on their own, to stop arriving. */
async function iconsSettled(): Promise<void> {
  let last = -1;
  for (let i = 0; i < 30; i++) {
    const count = container!.querySelectorAll('button svg, button img').length;
    if (count === last && count > 0) return;
    last = count;
    await act(async () => await new Promise((resolve) => setTimeout(resolve, 100)));
  }
}

async function shot(name: string): Promise<void> {
  await iconsSettled();
  for (const node of container!.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/console-${name}.png`, element: container! });
}

/** What buddy says, bubble by bubble. */
function lines(): string[] {
  return [...container!.querySelectorAll('[aria-live] p')].map((line) => line.textContent ?? '');
}

describe('getting started, as the window draws it', () => {
  it('meet: Meet switch-buddy on this computer, buddy beside its lines, the providers signed in here', async () => {
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [ready('claude'), ready('codex')] },
    };
    await render(false);
    expect(lines()[0]).toBe('Hey Louis! I’ll be your assistant for everything Switch Rooms.');
    expect(lines()).toHaveLength(3);
    expect(container!.querySelector('h1')?.textContent).toBe('Meet switch-buddy');
    // Not Console's old opening: no tile in the middle, no subtitle.
    expect(container!.textContent).not.toContain('Your first AI assistant in Switch Rooms');
    expect(container!.textContent).toContain('Signed in on this computer');
    await shot('meet');
  });

  it('meet-existing: someone who already has a buddy is offered to open it', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-louis' }];
    await render(true);
    expect(container!.querySelector('main')).toBeNull();
    expect(container!.textContent).toContain('Open switch-buddy');
    await shot('meet-existing');
  });

  it('meet-limit: the cloud box limit, with this computer as the way on', async () => {
    state.cloudMachines = [];
    state.cloudState = {
      kind: 'full',
      notice: {
        title: 'You’ve reached your cloud box limit',
        line: 'You have a cloud box in as many workspaces as you may.',
      },
    };
    await render(true);
    expect(container!.querySelector('[role="status"]')?.textContent).toContain(
      'You’ve reached your cloud box limit'
    );
    await shot('meet-limit');
  });

  it('provider-choice: Set up an AI provider for the cloud box, this computer at the foot', async () => {
    state.cloudMachines = [];
    await render(true);
    expect(lines()).toEqual(['To start things off, let’s set up an AI provider for me!']);
    expect(container!.querySelector('h1')?.textContent).toBe('Set up an AI provider');
    expect(container!.textContent).toContain('switch-buddy runs on your Switch Cloud.');
    await shot('provider-choice');
  });

  it('provider-choice-local: the other providers on this computer, a page further', async () => {
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [ready('claude'), signedOut('codex')] },
    };
    await render(false);
    await click('use other providers');
    expect(container!.textContent).toContain('Pick an AI provider to power switch-buddy:');
    await shot('provider-choice-local');
  });

  it('login-form: the login for the provider picked, alone above it', async () => {
    state.cloudMachines = [];
    await render(true);
    await click('Claude Code');
    expect(container!.textContent).toContain('All providers');
    await click('API key');
    await shot('login-form');
  });

  it('setting-up: buddy sets itself up on the box, stage by stage', async () => {
    state.cloudMachines = [];
    await render(true);
    await click('Claude Code');
    await click('Start with Claude Code');
    expect(container!.querySelector('h1')?.textContent).toBe('Setting up switch-buddy');
    expect(container!.textContent).toContain('Getting Switch Cloud ready');
    await shot('setting-up');
  });

  it('done: buddy says everything is set up', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-louis' });
    await render(true);
    await click('Claude Code');
    await click('Start with Claude Code');
    expect(lines()).toEqual(['Everything is set up, let’s start!']);
    await shot('done');
  });

  it('error: why the box failed, under the providers, with Try again', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'failed', error: 'Your cloud box did not start.', retryable: true };
    await render(true);
    expect(container!.querySelector('[role="alert"]')?.textContent).toBe(
      'Your cloud box did not start.'
    );
    await shot('error');
  });

  it('setting-up-error: why buddy could not be made, with Try again', async () => {
    state.cloudMachines = [];
    state.cloudState = { kind: 'ready', machine: box(ready('claude')) };
    state.createBuddy.mockRejectedValue(new Error('Every switch-buddy name is taken.'));
    await render(true);
    await click('Claude Code');
    await click('Start with Claude Code');
    expect(container!.querySelector('[role="alert"]')?.textContent).toContain(
      'Every switch-buddy name is taken.'
    );
    await shot('setting-up-error');
  });
});
