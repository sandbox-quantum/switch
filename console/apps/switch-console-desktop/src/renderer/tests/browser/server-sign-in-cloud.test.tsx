/**
 * Signing in to Switch Cloud, where someone new to Switch signs up as well as
 * signs in, in the browser: its one button says where it goes, not the name of
 * the identity provider behind it, and the page says an account is made there
 * too. Any other server keeps naming its provider.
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

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  vi.clearAllMocks();
  switchServers.switchCloud.mockResolvedValue({ url: SERVER.url });
  runInAction(() => {
    switchServersStore.servers = [SERVER];
    switchServersStore.authConfigs.clear();
  });
  switchServers.getAuthConfig.mockResolvedValue({
    passwordLoginEnabled: false,
    oidcEnabled: true,
    oidcProviderLabel: 'WorkOS',
    oidcLoginOptions: [],
    oidcBrowserHandoff: true,
    accountDeletionEnabled: false,
    testAccountResetEnabled: false,
    signupEnabled: false,
  });
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

const Harness = observer(function Harness({ cloud }: { cloud: boolean }) {
  const signIn = useServerSignIn('server');
  return (
    <ServerSignInFields
      signIn={signIn}
      authKit="now"
      cloud={cloud}
      idPrefix="test"
      onSignedIn={() => {}}
    />
  );
});

async function render(cloud: boolean): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<Harness cloud={cloud} />));
  await vi.waitFor(() => expect(container!.querySelector('button')).not.toBeNull());
  return container;
}

it('sends a Switch Cloud sign-in to the browser, saying an account is made there too', async () => {
  const el = await render(true);

  expect(el.textContent).toContain('Continue in your browser');
  expect(el.textContent).toContain('New to Switch Cloud? You create your account there too.');
  expect(el.textContent).not.toContain('WorkOS');
});

it('keeps naming the provider on any other server', async () => {
  const el = await render(false);

  expect(el.textContent).toContain('Continue with WorkOS');
  expect(el.textContent).not.toContain('New to Switch Cloud');
});
