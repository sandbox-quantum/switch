/**
 * A server signing in through WorkOS AuthKit has its page take the whole
 * window: as Console's sign-in page is drawn on first run, and once asked for
 * on a server's own page. Any other server, and one predating the field that
 * says so, keeps the browser.
 */
import { runInAction } from 'mobx';
import { observer } from 'mobx-react-lite';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { AuthKitStart } from '@renderer/features/switch-servers/server-sign-in';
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
  accountDeletionEnabled: false,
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

const Harness = observer(function Harness({
  cloud,
  authKit,
}: {
  cloud: boolean;
  authKit: AuthKitStart;
}) {
  const signIn = useServerSignIn('server');
  return (
    <ServerSignInFields
      signIn={signIn}
      cloud={cloud}
      authKit={authKit}
      idPrefix="test"
      onSignedIn={() => {}}
    />
  );
});

async function render(
  config: Record<string, unknown>,
  cloud: boolean,
  authKit: AuthKitStart = 'now'
): Promise<HTMLElement> {
  switchServers.getAuthConfig.mockResolvedValue({ ...BASE_CONFIG, ...config });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<Harness cloud={cloud} authKit={authKit} />));
  await vi.waitFor(() => expect(container!.textContent).not.toContain('Checking sign-in options'));
  return container;
}

function buttonNamed(el: HTMLElement, name: string): HTMLButtonElement {
  const button = [...el.querySelectorAll('button')].find((b) => b.textContent === name);
  if (!button) throw new Error(`No button named ${name}`);
  return button;
}

/** Where the window keeps room for AuthKit's page: over everything, outside the page that asked. */
function formPlace(_el: HTMLElement): HTMLElement | null {
  return document.body.querySelector('[data-testid="authkit-sign-in"]');
}

it('gives AuthKit’s sign-in the whole window as the page is drawn', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  const place = formPlace(el);
  expect(place).not.toBeNull();
  // Over the whole window, outside the page that asked for it.
  expect(place!.parentElement).toBe(document.body);
  expect(place!.className).toContain('fixed inset-0');
  const box = place!.getBoundingClientRect();
  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, {
    x: box.left,
    y: box.top,
    width: box.width,
    height: box.height,
  });
  // Nothing of Console's own is left to press beside it.
  expect(el.querySelectorAll('button')).toHaveLength(0);
  expect(el.textContent).not.toContain('browser');

  // The place is said again though it has not moved, for a page that was not up yet.
  await vi.waitFor(() =>
    expect(switchServers.moveSignInView).toHaveBeenLastCalledWith(
      'server',
      expect.objectContaining({ width: box.width, height: box.height })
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

  // Given up there, the form is one press away again.
  await act(async () => buttonNamed(el, 'Cancel').click());
  expect(switchServers.cancelOidcLogin).toHaveBeenCalledExactlyOnceWith('server');
  await vi.waitFor(() => expect(buttonNamed(el, 'Sign in')).toBeDefined());
  expect(formPlace(el)).toBeNull();

  await act(async () => buttonNamed(el, 'Sign in').click());
  await vi.waitFor(() => expect(formPlace(el)).not.toBeNull());
  expect(switchServers.oidcLogin).toHaveBeenCalledTimes(2);
  expect(switchServers.oidcLogin.mock.calls[1]![2]).not.toBeNull();
});

it('shows this page again when the sign-in on AuthKit’s is given up', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  await act(async () => waits.forEach((end) => end()));

  await vi.waitFor(() => expect(formPlace(el)).toBeNull());
  expect(buttonNamed(el, 'Sign in')).toBeDefined();
});

it('leaves the window alone on a server’s own page until the person asks to sign in', async () => {
  const el = await render({ signInProvider: 'workos' }, false, 'whenAsked');

  expect(formPlace(el)).toBeNull();
  expect(switchServers.oidcLogin).not.toHaveBeenCalled();

  await act(async () => buttonNamed(el, 'Sign in').click());

  await vi.waitFor(() => expect(formPlace(el)).not.toBeNull());
  expect(switchServers.oidcLogin.mock.calls[0]![2]).not.toBeNull();
});

it('moves on when the sign-in on the page finishes', async () => {
  const login = vi.spyOn(switchServersStore, 'oidcLogin').mockResolvedValue(true);
  const signedIn = vi.fn();
  switchServers.getAuthConfig.mockResolvedValue({ ...BASE_CONFIG, signInProvider: 'workos' });
  const Page = observer(function Page() {
    const signIn = useServerSignIn('server');
    return (
      <ServerSignInFields
        signIn={signIn}
        cloud
        authKit="now"
        idPrefix="test"
        onSignedIn={signedIn}
      />
    );
  });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<Page />));

  await vi.waitFor(() => expect(signedIn).toHaveBeenCalledExactlyOnceWith({ machine: null }));
  login.mockRestore();
});

it.each([
  ['signs in through another provider', { signInProvider: 'oidc' }],
  ['predates the field', {}],
  ['cannot hand a sign-in back', { signInProvider: 'workos', oidcBrowserHandoff: false }],
])('keeps the browser on a server that %s', async (_case, config) => {
  const el = await render(config, true);

  const button = [...el.querySelectorAll('button')].find((b) =>
    b.textContent?.startsWith('Continue')
  );
  await act(async () => button!.click());

  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, null);
  expect(formPlace(el)).toBeNull();
});
