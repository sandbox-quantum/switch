/**
 * A server signing in through WorkOS AuthKit has its page shown in a window of
 * Console's own, with the system browser one link away. Any other server, and
 * one predating the field that says so, keeps the browser.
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
  switchCloud: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers },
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
let cancelWait: (() => void) | null = null;

beforeEach(() => {
  vi.clearAllMocks();
  switchServers.switchCloud.mockResolvedValue({ url: SERVER.url });
  runInAction(() => {
    switchServersStore.servers = [SERVER];
    switchServersStore.authConfigs.clear();
  });
  // Waits until it is cancelled, as main does.
  switchServers.oidcLogin.mockImplementation(
    () =>
      new Promise((resolve) => {
        cancelWait = () =>
          resolve({ success: false, error: { kind: 'cancelled', message: 'Cancelled.' } });
      })
  );
  switchServers.cancelOidcLogin.mockImplementation(async () => cancelWait?.());
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
  cancelWait = null;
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

it('opens Switch Cloud’s AuthKit sign-in in Console, and says where a provider goes', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  expect(el.textContent).not.toContain('Continue in your browser');
  await act(async () => buttonNamed(el, 'Continue').click());

  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, true);
  await vi.waitFor(() =>
    expect(el.textContent).toContain('Finish signing in in the window that opened.')
  );
  expect(el.textContent).toContain('Google, GitHub, Microsoft');
  expect(el.textContent).not.toContain('Sign in with your browser instead');

  await act(async () => buttonNamed(el, 'Cancel').click());
  expect(switchServers.cancelOidcLogin).toHaveBeenCalledExactlyOnceWith('server');
  await vi.waitFor(() => expect(el.textContent).toContain('Sign in with your browser instead'));
});

it('keeps the browser one link away on an AuthKit server', async () => {
  const el = await render({ signInProvider: 'workos' }, true);

  await act(async () => buttonNamed(el, 'Sign in with your browser instead').click());

  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, false);
  await vi.waitFor(() => expect(el.textContent).toContain('Finish signing in in your browser.'));
});

it('opens AuthKit in Console on a server someone runs, naming its provider', async () => {
  const el = await render({ signInProvider: 'workos' }, false);

  await act(async () => buttonNamed(el, 'Continue with WorkOS').click());

  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, true);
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

  expect(switchServers.oidcLogin).toHaveBeenCalledExactlyOnceWith('server', null, false);
});
