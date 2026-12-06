/**
 * A server signing in through WorkOS AuthKit has its page shown on Console's
 * own sign-in page as soon as that is drawn, with the system browser one link
 * away. Any other server, and one predating the field that says so, keeps the
 * browser.
 */
import { runInAction } from 'mobx';
import { observer } from 'mobx-react-lite';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

const switchServers = vi.hoisted(() => ({
  getAuthConfig: vi.fn(),
  getConnectionStatus: vi.fn(),
  oidcLogin: vi.fn(),
  cancelOidcLogin: vi.fn(),
  moveSignInView: vi.fn(),
  switchCloud: vi.fn(),
}));

/** What the main process told this page, by event name. */
const heard = vi.hoisted(() => new Map<string, (data: unknown) => void>());

vi.mock('@renderer/lib/ipc', () => ({
  events: {
    on: (event: { name: string }, listener: (data: unknown) => void) => {
      heard.set(event.name, listener);
      return () => heard.delete(event.name);
    },
  },
  rpc: { switchServers },
}));

vi.mock('@renderer/features/switch-servers/warm-cloud-machine', () => ({
  warmCloudMachine: vi.fn(),
}));

import {
  ServerSignInFields,
  useServerSignIn,
} from '@renderer/features/switch-servers/server-sign-in';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';

const SERVER: SwitchServer = {
  id: 'server',
  name: 'Switch Cloud',
  url: 'https://cloud.example.com',
  dashboardUrl: null,
} as SwitchServer;

const BASE_CONFIG = {
  passwordLoginEnabled: false,
  oidcEnabled: true,
  oidcProviderLabel: 'WorkOS',
  oidcLoginOptions: [],
  oidcBrowserHandoff: true,
  testAccountResetEnabled: false,
  signupEnabled: false,
  deploymentKind: null,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;
/** Ends the sign-ins waited on, oldest first, as main does one that is cancelled or replaced. */
let waits: (() => void)[] = [];
const cancelled = { success: false, error: { kind: 'cancelled', message: 'Cancelled.' } };

beforeEach(() => {
  vi.clearAllMocks();
  heard.clear();
  waits = [];
  switchServers.switchCloud.mockResolvedValue({ url: SERVER.url });
  runInAction(() => {
    switchServersStore.servers = [SERVER];
    switchServersStore.authConfigs.clear();
  });
  // Waits until it is cancelled, as main does; a new sign-in cancels the one before it.
  switchServers.oidcLogin.mockImplementation(() => {
    waits.forEach((end) => end());
    return new Promise((resolve) => {
      waits = [() => resolve(cancelled)];
    });
  });
  switchServers.cancelOidcLogin.mockImplementation(async () => waits.forEach((end) => end()));
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

const Harness = observer(function Harness({ cloud }: { cloud: boolean }) {
  const signIn = useServerSignIn('server');
  return <ServerSignInFields signIn={signIn} cloud={cloud} idPrefix="test" onSignedIn={() => {}} />;
});

async function render(config: Record<string, unknown>, cloud: boolean): Promise<HTMLElement> {
  switchServers.getAuthConfig.mockResolvedValue({ ...BASE_CONFIG, ...config });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<Harness cloud={cloud} />));
  await vi.waitFor(() => expect(container!.querySelector('button')).not.toBeNull());
  return container;
}

function buttonNamed(el: HTMLElement, name: string): HTMLButtonElement {
  const button = [...el.querySelectorAll('button')].find((b) => b.textContent === name);
  if (!button) throw new Error(`No button named ${name}`);
  return button;
}

/** Where the page keeps room for AuthKit's own. */
function formPlace(el: HTMLElement): HTMLElement | null {
  return el.querySelector('[data-testid="authkit-sign-in"]');
}

it('shows AuthKit’s sign-in on the page as it is drawn, where the page keeps room for it', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  const place = formPlace(el);
  expect(place).not.toBeNull();
  const box = place!.getBoundingClientRect();
  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, {
    x: box.left,
    y: box.top,
    width: box.width,
    height: box.height,
  });
  expect(box.height).toBeGreaterThan(400);
  // No button to press first, and nothing sends the person to a browser.
  expect(el.textContent).not.toContain('Continue');
  expect(el.textContent).toContain('Sign in with your browser instead');

  // The place is followed as the page lays out.
  await act(async () => {
    container!.style.paddingTop = '37px';
  });
  await vi.waitFor(() =>
    expect(switchServers.moveSignInView).toHaveBeenLastCalledWith(
      'server',
      expect.objectContaining({ y: box.top + 37 })
    )
  );
});

it('waits on the browser once a provider picked on AuthKit’s page goes on there', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  await act(async () =>
    heard.get('switch-servers:sign-in-moved-to-browser')!({ serverId: 'other' })
  );
  expect(formPlace(el)).not.toBeNull();

  await act(async () =>
    heard.get('switch-servers:sign-in-moved-to-browser')!({ serverId: 'server' })
  );
  expect(formPlace(el)).toBeNull();
  expect(el.textContent).toContain('Finish signing in in your browser.');
  expect(el.textContent).not.toContain('Sign in with your browser instead');

  // Given up there, the form is one press away again, and so is the browser.
  await act(async () => buttonNamed(el, 'Cancel').click());
  expect(switchServers.cancelOidcLogin).toHaveBeenCalledExactlyOnceWith('server');
  await vi.waitFor(() => expect(el.textContent).toContain('Show the sign-in form'));
  expect(formPlace(el)).toBeNull();

  await act(async () => buttonNamed(el, 'Show the sign-in form').click());
  await vi.waitFor(() => expect(formPlace(el)).not.toBeNull());
  expect(switchServers.oidcLogin).toHaveBeenCalledTimes(2);
  expect(switchServers.oidcLogin.mock.calls[1]![2]).not.toBeNull();
});

it('keeps the browser one link away on an AuthKit server', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  await act(async () => buttonNamed(el, 'Sign in with your browser instead').click());

  expect(switchServers.oidcLogin).toHaveBeenLastCalledWith('server', null, null);
  await vi.waitFor(() => expect(el.textContent).toContain('Finish signing in in your browser.'));
  expect(formPlace(el)).toBeNull();
  // The form's own sign-in ending, replaced, does not take the browser's wait down.
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(el.textContent).toContain('Finish signing in in your browser.');
});

it('moves on when the sign-in on the page finishes', async () => {
  const login = vi.spyOn(switchServersStore, 'oidcLogin').mockResolvedValue(true);
  const signedIn = vi.fn();
  switchServers.getAuthConfig.mockResolvedValue({ ...BASE_CONFIG, signInProvider: 'workos' });
  const Page = observer(function Page() {
    const signIn = useServerSignIn('server');
    return <ServerSignInFields signIn={signIn} cloud idPrefix="test" onSignedIn={signedIn} />;
  });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<Page />));

  await vi.waitFor(() => expect(signedIn).toHaveBeenCalledExactlyOnceWith({ machine: null }));
  login.mockRestore();
});

it('shows AuthKit’s sign-in on the page of a server someone runs too', async () => {
  const el = await render({ signInProvider: 'workos' }, false);

  expect(formPlace(el)).not.toBeNull();
  expect(switchServers.oidcLogin.mock.calls[0]![2]).not.toBeNull();
});

it.each([
  ['signs in through another provider', { signInProvider: 'oidc' }],
  ['predates the field', {}],
  ['cannot hand a sign-in back', { signInProvider: 'workos', oidcBrowserHandoff: false }],
])('keeps the browser on a server that %s', async (_case, config) => {
  const el = await render(config, true);

  expect(el.textContent).not.toContain('Sign in with your browser instead');
  const button = [...el.querySelectorAll('button')].find((b) =>
    b.textContent?.startsWith('Continue')
  );
  await act(async () => button!.click());

  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, null);
  expect(formPlace(el)).toBeNull();
});
