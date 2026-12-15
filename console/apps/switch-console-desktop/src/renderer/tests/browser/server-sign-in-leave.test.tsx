/**
 * A sign-in waiting on the system browser belongs to the form that started it.
 * Leaving the form (Back, the dialog closed, another page) gives it up, so the
 * browser finishing it later cannot sign in with nothing on screen to move on,
 * and Cancel gives up only a sign-in this form is waiting on.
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

import { SignInStep } from '@renderer/features/switch-servers/AddServerModal';
import {
  ServerSignInFields,
  useServerSignIn,
} from '@renderer/features/switch-servers/server-sign-in';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { WizardChromeProvider } from '@renderer/lib/ui/wizard-frame';

const SERVER: SwitchServer = {
  id: 'server',
  name: 'Switch',
  url: 'https://switch.example.com',
  dashboardUrl: null,
} as SwitchServer;

let container: HTMLDivElement | null = null;
let root: Root | null = null;
let cancelWait: (() => void) | null = null;

beforeEach(() => {
  vi.clearAllMocks();
  switchServers.switchCloud.mockResolvedValue({ url: null });
  runInAction(() => {
    switchServersStore.servers = [SERVER];
    switchServersStore.authConfigs.clear();
  });
  switchServers.getAuthConfig.mockResolvedValue({
    passwordLoginEnabled: false,
    oidcEnabled: true,
    oidcProviderLabel: 'SSO',
    oidcLoginOptions: [],
    oidcBrowserHandoff: true,
    accountDeletionEnabled: false,
    testAccountResetEnabled: false,
    signupEnabled: false,
  });
  // Waits on the browser until it is cancelled, as main does.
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

const Harness = observer(function Harness() {
  const signIn = useServerSignIn('server');
  return (
    <ServerSignInFields
      signIn={signIn}
      authKit="now"
      cloud={false}
      idPrefix="test"
      onSignedIn={() => {}}
    />
  );
});

async function render(): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<Harness />));
  await vi.waitFor(() => expect(container!.textContent).toContain('Continue with SSO'));
  return container;
}

function buttonNamed(el: HTMLElement, name: string): HTMLButtonElement {
  const button = [...el.querySelectorAll('button')].find((b) => b.textContent === name);
  if (!button) throw new Error(`No button named ${name}`);
  return button;
}

it('gives up the browser sign-in when the form is left while it waits', async () => {
  const el = await render();
  await act(async () => buttonNamed(el, 'Continue with SSO').click());
  await vi.waitFor(() => expect(el.textContent).toContain('Finish signing in in your browser'));

  await act(async () => root!.unmount());
  root = null;

  expect(switchServers.cancelOidcLogin).toHaveBeenCalledExactlyOnceWith('server');
});

it('leaves nothing to give up when the form goes without a sign-in waiting', async () => {
  await render();
  await act(async () => root!.unmount());
  root = null;
  expect(switchServers.cancelOidcLogin).not.toHaveBeenCalled();
});

it('cancels from the form, and the form waits no more', async () => {
  const el = await render();
  await act(async () => buttonNamed(el, 'Continue with SSO').click());
  await vi.waitFor(() => expect(el.textContent).toContain('Finish signing in in your browser'));

  await act(async () => buttonNamed(el, 'Cancel').click());

  await vi.waitFor(() => expect(el.textContent).not.toContain('Finish signing in in your browser'));
  expect(switchServers.cancelOidcLogin).toHaveBeenCalledExactlyOnceWith('server');
  await act(async () => root!.unmount());
  root = null;
  expect(switchServers.cancelOidcLogin).toHaveBeenCalledOnce();
});

it('lets the wizard go back while the browser signs in, giving that sign-in up', async () => {
  const onBack = vi.fn();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <WizardChromeProvider chrome="page" exit={null}>
        <SignInStep server={SERVER} onBack={onBack} onClose={null} onSignedIn={() => {}} />
      </WizardChromeProvider>
    )
  );
  const el = container;
  await vi.waitFor(() => expect(el.textContent).toContain('Continue with SSO'));
  await act(async () => buttonNamed(el, 'Continue with SSO').click());
  await vi.waitFor(() => expect(el.textContent).toContain('Finish signing in in your browser'));

  const back = buttonNamed(el, 'Back');
  expect(back.disabled).toBe(false);
  await act(async () => back.click());

  expect(switchServers.cancelOidcLogin).toHaveBeenCalledWith('server');
  expect(onBack).toHaveBeenCalledOnce();
});
