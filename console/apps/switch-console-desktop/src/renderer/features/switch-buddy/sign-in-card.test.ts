// @vitest-environment jsdom
import { act, createElement, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderDefinition,
  setAgentProviderCatalogue,
} from '@shared/core/providers/agent-provider-registry';
import { BuddyKeyForm } from './buddy-key-form';
import type { BuddyProvider } from './buddy-providers';
import { SelectedPanel } from './provider-cards';
import type { Login } from './use-provider-setup';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc: {} }));
vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl: vi.fn() }));
// The form itself is chat-ui's GiveMachineLogin, tested there.
vi.mock('@renderer/features/machines/this-computer-key-form', () => ({
  ThisComputerKeyForm: ({ provider }: { provider: string }) =>
    createElement('div', { 'data-testid': 'key-form' }, `key form for ${provider}`),
}));

function definition(id: string, consoleSignIn: boolean, loginCommand: string) {
  return {
    id,
    name: id === 'tui' ? 'Tui CLI' : 'Web CLI',
    description: '',
    docUrl: 'https://example.test',
    cliLabel: id,
    shortName: id,
    loginCommand,
    consoleSignIn,
    knownAgentType: id,
    supportsAutoMode: true,
    newAgentAutoMode: true,
    newAgentAutoApprove: false,
    newAgentAutoApproveOnCloud: false,
    support: {
      id,
      loginKinds: ['api-key'],
      localSignIn: false,
      modelKey: null,
      browserSignIn: null,
      cloud: null,
    },
    supportsSubscriptionUsage: false,
  } satisfies AgentProviderDefinition;
}

beforeAll(() => {
  setAgentProviderCatalogue([
    // Its sign-in is a terminal app: Console cannot run it.
    definition('tui', false, 'tui'),
    definition('web', true, 'web login'),
  ]);
});

let root: Root | null = null;
let container: HTMLElement | null = null;

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  root = null;
});

async function show(node: ReactNode): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(node));
  return container;
}

function signedOut(id: string): BuddyProvider {
  return {
    id,
    name: id === 'tui' ? 'Tui CLI' : 'Web CLI',
    state: 'sign-in',
    detail: null,
    loginHelps: true,
  };
}

function panel(provider: BuddyProvider, keyForm: ReactNode | null, login: Login | null = null) {
  return createElement(SelectedPanel, {
    provider,
    login,
    busy: null,
    checked: null,
    keyForm,
    onStart: () => {},
    onSignIn: () => {},
    onCancelSignIn: () => {},
    onSignInCode: () => {},
    onInstall: () => {},
    onCheckAgain: () => {},
  });
}

const button = (page: HTMLElement, name: string) =>
  [...page.querySelectorAll('button')].find((each) => each.textContent?.trim() === name) ?? null;

describe("Meet switch-buddy's sign-in card", () => {
  it('signs a CLI whose sign-in is a terminal app in with the key form, not its command', async () => {
    const page = await show(panel(signedOut('tui'), createElement('div', null, 'THE KEY FORM')));
    expect(page.textContent).toContain('THE KEY FORM');
    expect(page.textContent).toContain('Give Tui CLI an API key here');
    expect(button(page, 'Sign in')).toBeNull();
    // A terminal still works.
    expect(page.textContent).toContain('Or run tui in a terminal, then press Check again.');
  });

  it('keeps "run this in a terminal" where there is neither a key form nor a sign-in Console runs', async () => {
    const page = await show(panel(signedOut('tui'), null));
    expect(page.textContent).toContain('Tui CLI signs in only in a terminal.');
    expect(button(page, 'Sign in')).toBeNull();
    expect(page.textContent).toContain('Or run tui in a terminal, then press Check again.');
  });

  it('offers a sign-in Console runs first, and the key form beside it', async () => {
    const page = await show(panel(signedOut('web'), createElement('div', null, 'THE KEY FORM')));
    expect(button(page, 'Sign in')).not.toBeNull();
    expect(page.textContent).toContain('THE KEY FORM');
    expect(page.textContent).toContain('Or run web login in a terminal');
  });

  it("shows a device flow's page and the code to enter there", async () => {
    const login: Login = {
      attemptId: 'a1',
      providerId: 'web',
      lines: [
        'To authenticate, visit https://github.com/login/device and enter code ABCD-1234',
        'Waiting for authorization...',
      ],
      ended: null,
    };
    const page = await show(panel(signedOut('web'), null, login));
    expect(page.querySelector('[aria-label="Sign-in code"]')?.textContent).toBe('ABCD-1234');
    expect(button(page, 'Open sign-in page')).not.toBeNull();
    expect(page.textContent).toContain('enter the code below');
  });
});

describe('the key form on the card', () => {
  const machine = { id: 'm1', name: 'This Mac' } as OwnedMachine;

  it('gives this computer the key once it runs agents', async () => {
    const page = await show(
      createElement(BuddyKeyForm, {
        serverId: 's1',
        provider: 'tui',
        providerName: 'Tui CLI',
        computer: { kind: 'ready', machine },
        turnOn: vi.fn(async () => {}),
        open: true,
        onSignedIn: () => {},
      })
    );
    expect(page.textContent).toContain('key form for tui');
  });

  it('turns this computer on first, when it does not run agents yet', async () => {
    const turnOn = vi.fn(async () => {});
    const page = await show(
      createElement(BuddyKeyForm, {
        serverId: 's1',
        provider: 'tui',
        providerName: 'Tui CLI',
        computer: { kind: 'off' },
        turnOn,
        open: true,
        onSignedIn: () => {},
      })
    );
    expect(page.textContent).not.toContain('key form for tui');
    await act(async () => button(page, 'Use an API key')!.click());
    expect(turnOn).toHaveBeenCalledOnce();
  });

  it('is behind a button where Console can run the sign-in itself', async () => {
    const page = await show(
      createElement(BuddyKeyForm, {
        serverId: 's1',
        provider: 'web',
        providerName: 'Web CLI',
        computer: { kind: 'ready', machine },
        turnOn: vi.fn(async () => {}),
        open: false,
        onSignedIn: () => {},
      })
    );
    expect(page.textContent).not.toContain('key form for web');
    await act(async () => button(page, 'Use an API key instead')!.click());
    expect(page.textContent).toContain('key form for web');
  });
});
