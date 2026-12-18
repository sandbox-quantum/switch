/**
 * The card that sets up an AI provider for switch-buddy: it starts the buddy
 * with a provider already signed in, installs one that is missing, and says
 * what went wrong, one error at a time. Where each provider stands comes from
 * what this computer already found, controller or not, and a check that never
 * comes back is said rather than left spinning.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

type Reported = { provider: string; ready: boolean; problem: string | null; detail: null };

const state = vi.hoisted(() => ({
  providers: [] as Reported[],
  createBuddy: vi.fn(),
  install: vi.fn(),
  recheck: vi.fn(async (): Promise<string | null> => null),
  onCreated: vi.fn(),
}));

vi.mock('@renderer/features/switch-buddy/create-buddy', () => ({
  createBuddy: state.createBuddy,
}));
vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    featureFlags: { get: async () => ({ success: false }) },
    providers: {
      install: state.install,
      startLogin: vi.fn(),
      cancelLogin: vi.fn(async () => undefined),
    },
  },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { statusFor: () => ({ user: { name: 'Max Tam', email: null } }) },
}));
vi.mock('@renderer/lib/components/agent-icon', () => ({ AgentIcon: () => null }));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: vi.fn() }));

import { ProviderSetup } from '@renderer/features/switch-buddy/provider-setup';
import type { ThisComputerFollowed } from '@renderer/features/switch-buddy/use-this-computer';
import '@renderer/index.css';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

const ready = (provider: string): Reported => ({
  provider,
  ready: true,
  problem: null,
  detail: null,
});
const missing = (provider: string): Reported => ({
  provider,
  ready: false,
  problem: 'not installed',
  detail: null,
});

beforeEach(() => {
  state.providers = [];
  state.createBuddy.mockReset();
  state.install.mockReset();
  state.onCreated.mockReset();
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
});

/** This computer as it reports its providers to Switch, unless `followed` says otherwise. */
function reporting(): ThisComputerFollowed {
  return {
    state: { kind: 'ready', machine: { id: 'm-1', providers: state.providers } as never },
    providers: state.providers.map((each) => ({ ...each, loginHelps: true })),
    recheck: state.recheck,
    retry: () => {},
    turnOn: async () => {},
  };
}

async function render(
  followed: ThisComputerFollowed = reporting(),
  startWith: string | null = null
) {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <ProviderSetup
        serverId="srv-1"
        workspaceId="ws-1"
        onCreated={state.onCreated}
        handOff={null}
        thisComputer={followed}
        startWith={startWith}
      />
    )
  );
}

/** Draws the card again as `followed` now says, as its parent would. */
async function rerender(followed: ThisComputerFollowed, startWith: string | null) {
  await act(async () =>
    root!.render(
      <ProviderSetup
        serverId="srv-1"
        workspaceId="ws-1"
        onCreated={state.onCreated}
        handOff={null}
        thisComputer={followed}
        startWith={startWith}
      />
    )
  );
}

function tagOf(name: string): string {
  const card = [...container!.querySelectorAll('button')].find((b) =>
    b.textContent?.includes(name)
  );
  if (!card) throw new Error(`no card "${name}"`);
  return card.textContent ?? '';
}

async function click(label: string) {
  const button = [...container!.querySelectorAll('button')].find((b) =>
    b.textContent?.includes(label)
  );
  if (!button) throw new Error(`no button "${label}"`);
  await act(async () => button.click());
}

function alert(): string | null {
  return container!.querySelector('[role="alert"]')?.textContent ?? null;
}

describe('ProviderSetup', () => {
  it('starts the buddy with the provider signed in here', async () => {
    state.providers = [ready('claude'), missing('codex')];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render();

    await click('Start with Claude Code');

    expect(state.createBuddy).toHaveBeenCalledWith({
      serverId: 'srv-1',
      workspaceId: 'ws-1',
      machineId: 'm-1',
      provider: 'claude',
      person: { name: 'Max Tam', email: null },
    });
    expect(state.onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
  });

  it('says why the buddy could not be created, and lets the person try again', async () => {
    state.providers = [ready('claude')];
    state.createBuddy.mockRejectedValue(new Error('Your computer went offline.'));
    await render();

    await click('Start with Claude Code');

    expect(alert()).toContain('Your computer went offline.');
    expect(state.onCreated).not.toHaveBeenCalled();
    const start = [...container!.querySelectorAll('button')].find((b) =>
      b.textContent?.includes('Start with Claude Code')
    )!;
    expect(start.disabled).toBe(false);
  });

  it('installs a provider that is missing, and says when that fails', async () => {
    state.providers = [missing('claude'), missing('codex')];
    state.install.mockResolvedValue({
      success: false,
      error: { type: 'no-install-command' },
    });
    await render();

    // Nothing ready or signed out: the first is picked once the person chooses it.
    await click('Claude Code');
    await click('Install Claude Code');

    expect(state.install).toHaveBeenCalledWith('claude');
    expect(alert()).toContain('can’t install Claude Code on this computer');
  });

  it('offers installing by hand, and the Check again it tells the person to press', async () => {
    state.providers = [missing('claude')];
    state.install.mockResolvedValue({ success: false, error: { type: 'no-install-command' } });
    await render();

    await click('Claude Code');
    await click('Install Claude Code');
    const labels = [...container!.querySelectorAll('button')].map((b) => b.textContent ?? '');
    expect(labels).toContain('Try again');
    expect(labels).toContain('How to install Claude Code');

    state.recheck.mockClear();
    await click('Check again');
    expect(state.recheck).toHaveBeenCalled();
  });

  it('offers Check again before any install, for a CLI installed in a terminal', async () => {
    state.providers = [missing('claude')];
    await render();

    await click('Claude Code');
    state.recheck.mockClear();
    await click('Check again');
    expect(state.recheck).toHaveBeenCalled();
  });

  it('checks again when the window is focused, at most every 15 seconds', async () => {
    state.providers = [missing('claude')];
    await render();
    state.recheck.mockClear();

    await act(async () => window.dispatchEvent(new Event('focus')));
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(state.recheck).toHaveBeenCalledTimes(1);
  });

  it('says which program an install needed instead of the shell error', async () => {
    state.providers = [missing('opencode')];
    state.install.mockResolvedValue({
      success: false,
      error: {
        type: 'command-failed',
        message: 'The install needs npm, which this computer does not have.',
        output: "npm : The term 'npm' is not recognized… Check the spelling of the name",
        missingCommand: 'npm',
      },
    });
    await render();

    await click('OpenCode');
    await click('Install OpenCode');
    expect(alert()).toContain('needs Node.js');
    expect(alert()).not.toContain('Check the spelling');
  });

  it('keeps what the picked provider needs next pinned in view, with its error', async () => {
    state.providers = [missing('claude')];
    state.install.mockResolvedValue({ success: false, error: { type: 'no-install-command' } });
    await render();

    await click('Claude Code');
    await click('Install Claude Code');
    const panel = container!.querySelector<HTMLElement>('[data-slot="provider-action"]')!;
    expect(getComputedStyle(panel).position).toBe('sticky');
    expect(panel.querySelector('[role="alert"]')?.textContent).toContain(
      'can’t install Claude Code'
    );
  });

  it('clears the last error when the person starts again', async () => {
    state.providers = [ready('claude')];
    state.createBuddy
      .mockRejectedValueOnce(new Error('First try failed.'))
      .mockReturnValueOnce(new Promise(() => {}));
    await render();

    await click('Start with Claude Code');
    expect(alert()).toContain('First try failed.');

    await click('Start with Claude Code');
    expect(alert()).toBeNull();
    expect(container!.textContent).toContain('Creating switch-buddy…');
  });

  it('goes by what this computer found while it runs no agents for Switch, rather than checking forever', async () => {
    // This computer is not a machine of the workspace yet, so no controller
    // reports; Console's own check found Claude Code signed in and Codex missing.
    const turnOn = vi.fn(async () => {});
    await render({
      ...reporting(),
      state: { kind: 'off' },
      providers: [
        { ...ready('claude'), loginHelps: true },
        { ...missing('codex'), loginHelps: true },
      ],
      turnOn,
    });

    expect(tagOf('Claude Code')).toContain('Signed in on this computer');
    expect(tagOf('Codex')).toContain('Not installed');
    expect(container!.textContent).not.toContain('needs your OK');
    expect(turnOn).not.toHaveBeenCalled();

    // Starting buddy is the say-so: this computer is turned on, with nothing more asked.
    await click('Start with Claude Code');
    expect(turnOn).toHaveBeenCalledTimes(1);
  });

  it('says when checks have not come back after a while, and checks again', async () => {
    vi.useFakeTimers();
    try {
      await render({ ...reporting(), state: { kind: 'off' }, providers: null });
      expect(tagOf('Claude Code')).toContain('Checking…');
      expect(alert()).toBeNull();

      await act(async () => vi.advanceTimersByTime(45_000));
      expect(alert()).toContain('is taking longer than it should');
      state.recheck.mockClear();
      await click('Check again');
      expect(state.recheck).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not check every provider again on focus while no controller reports', async () => {
    await render({
      ...reporting(),
      state: { kind: 'off' },
      providers: [{ ...missing('claude'), loginHelps: true }],
    });
    state.recheck.mockClear();
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(state.recheck).not.toHaveBeenCalled();
  });

  it('starts the provider it was opened with, once, without the person clicking', async () => {
    state.providers = [ready('claude'), ready('codex')];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    await render(reporting(), 'codex');

    expect(state.createBuddy).toHaveBeenCalledTimes(1);
    expect(state.createBuddy).toHaveBeenCalledWith(expect.objectContaining({ provider: 'codex' }));
    expect(state.onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
  });

  it('says why a start it was opened with failed, and leaves trying again to the person', async () => {
    state.providers = [ready('claude')];
    state.createBuddy.mockRejectedValue(new Error('Your computer went offline.'));
    await render(reporting(), 'claude');

    expect(alert()).toContain('Your computer went offline.');
    expect(state.createBuddy).toHaveBeenCalledTimes(1);
    await click('Start with Claude Code');
    expect(state.createBuddy).toHaveBeenCalledTimes(2);
  });

  it('starts nothing when the provider it was opened with is no longer signed in, and says what it needs', async () => {
    state.providers = [
      { provider: 'claude', ready: false, problem: 'not logged in', detail: null },
      ready('codex'),
    ];
    await render(reporting(), 'claude');

    expect(state.createBuddy).not.toHaveBeenCalled();
    const labels = [...container!.querySelectorAll('button')].map((b) => b.textContent ?? '');
    expect(labels.some((label) => label.includes('Sign in'))).toBe(true);
    expect(labels).not.toContain('Start with Codex');
  });

  it('checks the provider it was opened with again first, and starts nothing when that check finds it signed out', async () => {
    let finishCheck: (value: string | null) => void = () => {};
    state.recheck.mockImplementationOnce(
      () => new Promise<string | null>((resolve) => (finishCheck = resolve))
    );
    state.providers = [ready('claude')];
    await render(reporting(), 'claude');
    expect(state.recheck).toHaveBeenCalled();
    expect(state.createBuddy).not.toHaveBeenCalled();

    // The page that offered it saw Claude Code signed in; it has been signed out since.
    state.providers = [
      { provider: 'claude', ready: false, problem: 'not logged in', detail: null },
    ];
    await rerender(reporting(), 'claude');
    await act(async () => finishCheck(null));

    expect(state.createBuddy).not.toHaveBeenCalled();
    const labels = [...container!.querySelectorAll('button')].map((b) => b.textContent ?? '');
    expect(labels.some((label) => label.includes('Sign in'))).toBe(true);
  });

  it('turns this computer on for a start made before it was known whether it runs agents', async () => {
    const turnOn = vi.fn(async () => {});
    state.providers = [ready('claude')];
    state.createBuddy.mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
    const as = (kind: 'starting' | 'off' | 'ready'): ThisComputerFollowed => ({
      ...reporting(),
      state:
        kind === 'ready'
          ? { kind, machine: { id: 'm-1', providers: state.providers } as never }
          : { kind },
      turnOn,
    });

    // Opened while whether this computer runs agents is still being read.
    await render(as('starting'), 'claude');
    expect(state.createBuddy).not.toHaveBeenCalled();
    expect(turnOn).not.toHaveBeenCalled();

    // It does not: the start that is waiting turns it on, rather than waiting for ever.
    await rerender(as('off'), 'claude');
    expect(turnOn).toHaveBeenCalledTimes(1);

    await rerender(as('ready'), 'claude');
    expect(state.createBuddy).toHaveBeenCalledTimes(1);
    expect(state.onCreated).toHaveBeenCalledWith({ agentId: 'a-1', name: 'switch-buddy-max-tam' });
  });
});
