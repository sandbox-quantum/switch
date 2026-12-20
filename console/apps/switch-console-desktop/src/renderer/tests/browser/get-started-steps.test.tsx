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
  computer: { kind: 'off' } as
    | { kind: 'off' }
    | { kind: 'ready'; machine: { id: string; providers: Reported[] } },
  early: null as Reported[] | null,
  agents: [] as { agentId: string; name: string }[] | undefined,
  cloudMachines: undefined as CloudMachine[] | null | undefined,
  cloudState: { kind: 'starting', line: 'Getting your cloud box ready…' } as unknown,
  createBuddy: vi.fn(),
}));

vi.mock('@renderer/features/switch-buddy/use-this-computer', async (importOriginal) => ({
  ...(await importOriginal<typeof ThisComputerModule>()),
  useThisComputer: () => ({
    state: state.computer,
    // What the controller reports once it does, else what Console's own check found.
    providers: state.computer.kind === 'ready' ? state.computer.machine.providers : state.early,
    recheck: vi.fn(),
    retry: vi.fn(),
    turnOn: vi.fn(async () => {}),
  }),
}));
vi.mock('@renderer/features/switch-buddy/create-buddy', () => ({
  createBuddy: state.createBuddy,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  MANAGED_AGENTS_KEY: 'managed-agents',
  useManagedAgents: () => ({
    data: state.agents,
    error: null,
    refetch: vi.fn(),
    isFetchedAfterMount: state.agents !== undefined,
    isFetching: false,
  }),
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
vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl: vi.fn(async () => {}) }));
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
const onHasBuddy = vi.fn();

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
  onHasBuddy.mockReset();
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
          onHasBuddy={onHasBuddy}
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

/** No AI provider is signed in here, so buddy starts on the cloud box. */
function nothingReadyHere(): void {
  state.early = [signedOut('claude'), signedOut('codex')];
}

/** Where buddy will run, as the location switch has it. */
function place(): string | undefined {
  return container!
    .querySelector('[data-testid="run-place-switch"] [aria-pressed="true"]')
    ?.textContent?.trim();
}

/** What buddy says, bubble by bubble. */
function lines(): string[] {
  return [...container!.querySelectorAll('[aria-live] p')].map((line) => line.textContent ?? '');
}

describe('getting started, as the window draws it', () => {
  it('meet: on this computer, buddy asks as on the cloud box, the providers signed in here', async () => {
    state.computer = {
      kind: 'ready',
      machine: { id: 'm-1', providers: [ready('claude'), ready('codex')] },
    };
    await render(false);
    expect(lines()).toEqual(['To start things off, let’s set up an AI provider for me!']);
    expect(container!.querySelector('h1')?.textContent).toBe('Set up an AI provider');
    // Not Console's old opening: no tile in the middle, no subtitle.
    expect(container!.textContent).not.toContain('Your first AI assistant in Switch Rooms');
    expect(container!.textContent).toContain('Signed in on this computer');
    await shot('meet');
  });

  it('meet-existing: someone who already has a buddy is asked nothing, and the first run ends', async () => {
    state.agents = [{ agentId: 'a-1', name: 'switch-buddy-louis' }];
    await render(true);
    expect(onHasBuddy).toHaveBeenCalledTimes(1);
    expect(container!.querySelector('h1')).toBeNull();
    expect(lines()).toEqual([]);
    expect(container!.querySelectorAll('button')).toHaveLength(0);
  });

  it('meet-limit: the cloud box limit, with the switch to this computer above it', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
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

  it('provider-choice: Set up an AI provider for the cloud box, under the location switch', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
    await render(true);
    expect(lines()).toEqual(['To start things off, let’s set up an AI provider for me!']);
    expect(container!.querySelector('h1')?.textContent).toBe('Set up an AI provider');
    expect(place()).toBe('Switch Cloud');
    expect(container!.textContent).toContain('Keeps running when this computer is off.');
    // As the dashboard has it: no line over the cards on Switch Cloud.
    expect(container!.textContent).not.toContain('starts with no AI logins');
    expect(container!.textContent).not.toContain('Pick an AI provider to power switch-buddy:');
    await shot('provider-choice');
  });

  it('place-default: a provider signed in here starts buddy on this computer, the box a click away', async () => {
    state.cloudMachines = [];
    await render(true);
    expect(place()).toBe('This computer');
    expect(container!.textContent).toContain('Signed in on this computer');
    await click('Switch Cloud');
    expect(place()).toBe('Switch Cloud');
    await shot('place-default');
  });

  it('provider-choice-local: the other providers on this computer, a page further, as found here', async () => {
    // Not yet running agents for the workspace: the providers go by Console's own check.
    state.computer = { kind: 'off' };
    state.early = [ready('claude'), signedOut('codex')];
    await render(false);
    await click('use other providers');
    expect(lines()).toEqual(['To start things off, let’s set up an AI provider for me!']);
    expect(container!.textContent).toContain('Pick an AI provider to power switch-buddy:');
    expect(container!.textContent).not.toContain('needs your OK');
    const tile = (name: string) =>
      [...container!.querySelectorAll<HTMLButtonElement>('li button')].find((b) =>
        label(b).startsWith(name)
      );
    expect(label(tile('Claude Code') as HTMLButtonElement)).toContain('Signed in on this computer');
    expect(label(tile('OpenAI Codex') as HTMLButtonElement)).toContain('Not signed in');
    await shot('provider-choice-local');
  });

  it('login-form-browser: a browser sign-in first, named for the account it signs in with', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
    await render(true);
    await click('Claude Code');
    expect(
      container!.querySelector('[aria-label="Sign in with browser"]')?.getAttribute('aria-pressed')
    ).toBe('true');
    expect(container!.textContent).toContain('Sign in with your Claude account');
    expect(container!.textContent).not.toContain('runs the sign-in once it is up');
    expect(container!.textContent).not.toContain('Use Vertex AI instead');
    expect(container!.textContent).toContain('Vertex AI');
    const labels = [...container!.querySelectorAll('button')].map(label);
    expect(labels).toContain('Sign in with Claude');
    await shot('login-form-browser');
  });

  it('login-form: the login for the provider picked, alone above it', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
    await render(true);
    await click('Claude Code');
    expect(container!.textContent).toContain('All providers');
    await click('API key');
    expect(container!.textContent).toContain(
      'It is encrypted here, on this computer, for your Switch Cloud box alone'
    );
    await shot('login-form');
  });

  it('setting-up: buddy sets itself up on the box, stage by stage', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
    await render(true);
    await click('Claude Code');
    await click('Sign in with Claude');
    expect(container!.querySelector('h1')?.textContent).toBe('Setting up switch-buddy');
    expect(container!.textContent).toContain('Getting Switch Cloud ready');
    await shot('setting-up');
  });

  it('setting-up-sign-in: the box’s sign-in waits on the person, the code to copy first', async () => {
    const { rpc } = await import('@renderer/lib/ipc');
    vi.mocked(rpc.managedAgents.machineBrowserSignIn).mockResolvedValue({
      state: 'open',
      url: 'https://auth.openai.com/codex/device',
      userCode: 'K7QM-4XWP',
      needsCode: false,
    });
    state.cloudMachines = [];
    nothingReadyHere();
    state.cloudState = { kind: 'ready', machine: box(signedOut('codex')) };
    await render(true);
    await click('OpenAI Codex');
    await click('Sign in with ChatGPT');
    // The box's sign-in is read every so often, and its page shows once it is read open.
    await vi.waitFor(
      async () => {
        await settle();
        expect(lines()).toContain(
          'Your turn: copy the code, then sign in with your ChatGPT account.'
        );
      },
      { timeout: 8000, interval: 200 }
    );
    const yours = container!.querySelector('li[data-state="yours"]');
    expect(yours?.textContent).toBe('Sign in to OpenAI Codex · your turn');
    expect(container!.textContent).toContain('Copy this code');
    expect(container!.textContent).toContain('Copy code & open sign-in page');
    await shot('setting-up-sign-in');

    // One click copies the code and opens the page; then it only opens it again.
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    const both = [...container!.querySelectorAll('a')].find((a) =>
      a.textContent?.includes('Copy code & open sign-in page')
    )!;
    await act(async () => both.click());
    await settle();
    expect(writeText).toHaveBeenCalledWith('K7QM-4XWP');
    const { openExternalUrl } = await import('@renderer/lib/open-external');
    expect(openExternalUrl).toHaveBeenCalledWith(
      'https://auth.openai.com/codex/device',
      'Could not open the sign-in page'
    );
    expect(container!.textContent).toContain('Code copied');
    expect(container!.textContent).toContain('Open the page again');
    await shot('setting-up-sign-in-opened');
    vi.mocked(rpc.managedAgents.machineBrowserSignIn).mockResolvedValue({ state: 'starting' });
  });

  it('login-form-opencode: how to make the OpenCode Go key, with the console a click away', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
    state.cloudState = { kind: 'ready', machine: box(signedOut('opencode')) };
    await render(true);
    await click('OpenCode');
    const link = container!.querySelector<HTMLAnchorElement>(
      'a[href="https://opencode.ai/console"]'
    );
    expect(link?.textContent).toContain('OpenCode console');
    expect(container!.textContent).toContain('Personal API keys');
    await shot('login-form-opencode');
  });

  it('done: buddy says everything is set up', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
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
    nothingReadyHere();
    state.cloudState = { kind: 'failed', error: 'Your cloud box did not start.', retryable: true };
    await render(true);
    expect(container!.querySelector('[role="alert"]')?.textContent).toBe(
      'Your cloud box did not start.'
    );
    await shot('error');
  });

  it('setting-up-error: why buddy could not be made, with Try again', async () => {
    state.cloudMachines = [];
    nothingReadyHere();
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
