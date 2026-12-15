/**
 * The generic sign-in step: it starts the sign-in at the vendor, waits for the
 * browser to finish, and shows the account connected once the server has kept
 * it, with no confirm in between. A refusal never strands the dialog: one the
 * server gives while connecting shows its reason and lets the dialog close,
 * and a cancel of a sign-in already gone is a cancel. A service that takes a
 * token or keys pasted in place of the sign-in offers each under it, on a
 * paste step that asks for the same site.
 */
import { type ReactNode, act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import { RpcError, serializeRpcError } from '@shared/lib/ipc/rpc-error';

const switchServers = vi.hoisted(() => ({
  startServiceConnection: vi.fn(),
  getServiceFlow: vi.fn(),
  cancelServiceConnection: vi.fn(),
  connectServiceWithPaste: vi.fn(),
  disconnectService: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers },
}));

vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useModalContext: () => ({ setCloseGuard: () => {} }),
}));

import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { serverServiceCalls } from '@renderer/features/switch-servers/service-calls';
import { ServiceConnectStep } from '@renderer/features/switch-servers/service-connect-step';

const EXAMPLE: ConnectionCatalogEntry = {
  slug: 'example',
  name: 'Example',
  category: 'Development',
  description: 'Example access',
  publisher: null,
  links: null,
  enabled: true,
  auth_type: 'oauth',
  connectable: true,
  status: 'not_connected',
  unavailable_reason: null,
  unavailable_code: null,
  sign_in_unavailable_reason: null,
  server_setup_needed: false,
  read_only_reason: null,
  pass_through: false,
  grant_levels: false,
  levels_from_vendor: false,
  token_lifetime: null,
  agent_access_note: null,
  loopback_ports: null,
  key: null,
  sign_in_choices: null,
  paste: [],
  method: null,
  access_note: null,
  reconnect_code: null,
  reconnect_reason: null,
  external_identity: null,
  choices: null,
  consent: null,
  connect_levels: [],
  replaced_by: [],
  access_limit: null,
  app: null,
  workspace_enabled: null,
  organization_locked: false,
  custom: null,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  for (const mock of Object.values(switchServers)) mock.mockReset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(step: ReactNode): Promise<void> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <Dialog open>
        <DialogContent>{step}</DialogContent>
      </Dialog>
    )
  );
}

function button(name: RegExp, within: ParentNode = document): HTMLButtonElement | undefined {
  return [...within.querySelectorAll('button')].find((b) => name.test(b.textContent ?? ''));
}

function dialog(): HTMLElement {
  return document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
}

function closable(): boolean {
  return dialog().querySelector('[data-slot="dialog-close"]') !== null;
}

function refusal(status: number, detail: string, retryable?: boolean): RpcError {
  return new RpcError(
    serializeRpcError(
      Object.assign(new Error(`Switch gateway returned ${status}`), {
        name: 'GatewayError',
        kind: 'http',
        status,
        detail,
        ...(retryable === undefined ? {} : { retryable }),
      })
    )
  );
}

function connectStep(
  onConnected: (warning: string | null) => void = () => {},
  connection: ConnectionCatalogEntry = EXAMPLE,
  startOn: 'token' | 'keys' | null = null
) {
  return (
    <ServiceConnectStep
      levels={[]}
      calls={serverServiceCalls('server')}
      connection={connection}
      reconnecting={false}
      agentsOn={[]}
      startOn={startOn}
      onBack={() => {}}
      onConnected={onConnected}
    />
  );
}

const SITES = ['datadoghq.com', 'datadoghq.eu', 'us5.datadoghq.com'];
const DATADOG: ConnectionCatalogEntry = {
  ...EXAMPLE,
  slug: 'datadog',
  name: 'Datadog',
  sign_in_choices: [
    {
      name: 'site',
      label: 'Datadog site',
      secret: false,
      help: 'The address you open Datadog at, without app.',
      choices: SITES,
    },
  ],
};

async function pick(label: string, choice: string) {
  await act(async () => dialog().querySelector<HTMLElement>(`[aria-label="${label}"]`)!.click());
  await vi.waitFor(() =>
    expect(document.querySelectorAll('[role="option"]').length).toBeGreaterThan(0)
  );
  const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(
    (candidate) => candidate.textContent?.trim() === choice
  )!;
  await act(async () => option.click());
}

const CALLBACK = 'https://switch.example.test/gateway/service-connections/example/flows/callback';

/**
 * Opens a step with nothing to ask first, which starts the sign-in at once,
 * returning to the server's `callbackUrl` where one is given; the flow then
 * reads whatever `getServiceFlow` answers.
 */
async function signIn(step: ReactNode, callbackUrl: string | null = null): Promise<void> {
  switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl });
  await render(step);
  await vi.waitFor(() =>
    expect(switchServers.startServiceConnection).toHaveBeenCalledExactlyOnceWith(
      'server',
      'example',
      {},
      null
    )
  );
}

function reconnectStep() {
  return (
    <ServiceConnectStep
      levels={[]}
      calls={serverServiceCalls('server')}
      connection={{ ...EXAMPLE, status: 'connected' }}
      reconnecting
      agentsOn={[]}
      startOn={null}
      onBack={() => {}}
    />
  );
}

it('says what limits agent access before the sign-in starts', async () => {
  await render(
    <ServiceConnectStep
      levels={[]}
      calls={serverServiceCalls('server')}
      connection={{
        ...EXAMPLE,
        agent_access_note: 'Agents have Example for the hour after each sign-in.',
      }}
      reconnecting={false}
      agentsOn={[]}
      startOn={null}
      onBack={() => {}}
      onConnected={() => {}}
    />
  );

  expect(dialog().textContent).toContain('Agents have Example for the hour after each sign-in.');
});

it('says before the sign-in that the vendor will warn of an app it is still verifying', async () => {
  await render(
    <ServiceConnectStep
      levels={[]}
      calls={serverServiceCalls('server')}
      connection={{ ...EXAMPLE, publisher: 'Google', sign_in_app: 'server', app_in_review: true }}
      reconnecting={false}
      agentsOn={[]}
      startOn={null}
      onBack={() => {}}
      onConnected={() => {}}
    />
  );

  expect(dialog().textContent).toContain("Google will warn that this app isn't verified");
});

it('says nothing of a review for an app the vendor has verified', async () => {
  await render(reconnectStep());

  expect(dialog().textContent).not.toContain("isn't verified");
});

it('goes straight to the sign-in for a service with nothing to ask first', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  await signIn(connectStep());

  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Finish signing in in your browser/));
  expect(button(/^(connect|continue to) example/i, dialog())).toBeUndefined();
});

it('still says what limits agent access once the service is connected', async () => {
  await render(
    <ServiceConnectStep
      levels={[]}
      calls={serverServiceCalls('server')}
      connection={{
        ...EXAMPLE,
        status: 'connected',
        agent_access_note: 'Agents have Example for up to an hour after each sign-in.',
      }}
      reconnecting={false}
      agentsOn={[]}
      startOn={null}
      onBack={() => {}}
      onConnected={() => {}}
    />
  );

  expect(dialog().textContent).toMatch(/Example connected/);
  expect(dialog().textContent).toContain(
    'Agents have Example for up to an hour after each sign-in.'
  );
});

it('asks for the site first, and signs in at the one picked', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl: null });
  await render(connectStep(() => {}, DATADOG));

  await vi.waitFor(() => expect(button(/^continue to datadog/i, dialog())).toBeDefined());
  expect(dialog().textContent).toContain('The address you open Datadog at, without app.');
  // Nothing is picked yet, so the sign-in cannot start.
  expect(button(/^continue to datadog/i, dialog())!.disabled).toBe(true);
  // The picker sits above the button that starts the sign-in.
  const picker = dialog().querySelector<HTMLElement>('[aria-label="Datadog site"]')!;
  const connect = button(/^continue to datadog/i, dialog())!;
  expect(picker.compareDocumentPosition(connect) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

  await pick('Datadog site', 'datadoghq.eu');
  expect(dialog().querySelector('[aria-label="Datadog site"]')?.textContent).toContain(
    'datadoghq.eu'
  );
  expect(button(/^continue to datadog/i, dialog())!.disabled).toBe(false);
  await act(async () => button(/^continue to datadog/i, dialog())!.click());

  expect(switchServers.startServiceConnection).toHaveBeenCalledExactlyOnceWith(
    'server',
    'datadog',
    { site: 'datadoghq.eu' },
    null
  );
  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Finish signing in in your browser/));
  expect(dialog().querySelector('[aria-label="Datadog site"]')).toBeNull();
});

it('shows the account an app pins as fixed, and signs in there', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl: null });
  await render(
    connectStep(() => {}, {
      ...EXAMPLE,
      sign_in_choices: [
        {
          name: 'account',
          label: 'Account',
          secret: false,
          help: null,
          choices: ['myorg-myaccount'],
          pinned: true,
        },
      ],
    })
  );

  await vi.waitFor(() =>
    expect(button(/^(connect|continue to) example/i, dialog())!.disabled).toBe(false)
  );
  expect(dialog().querySelector('[aria-label="Account"]')).toBeNull();
  expect(dialog().textContent).toContain('myorg-myaccount');
  await act(async () => button(/^(connect|continue to) example/i, dialog())!.click());
  expect(switchServers.startServiceConnection).toHaveBeenCalledExactlyOnceWith(
    'server',
    'example',
    { account: 'myorg-myaccount' },
    null
  );
});

it('starts on the site the person connected at when they connect again', async () => {
  switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl: null });
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  await render(
    connectStep(() => {}, {
      ...DATADOG,
      status: 'needs_reauthorization',
      choices: { site: 'us5.datadoghq.com' },
    })
  );

  await vi.waitFor(() => expect(button(/^continue to datadog/i, dialog())!.disabled).toBe(false));
  expect(dialog().querySelector('[aria-label="Datadog site"]')?.textContent).toContain(
    'us5.datadoghq.com'
  );
  await act(async () => button(/^continue to datadog/i, dialog())!.click());
  expect(switchServers.startServiceConnection).toHaveBeenCalledWith(
    'server',
    'datadog',
    { site: 'us5.datadoghq.com' },
    null
  );
});

it('asks which level to sign in at, and signs in at the one picked', async () => {
  switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl: null });
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  await render(
    <ServiceConnectStep
      levels={['read', 'write']}
      calls={serverServiceCalls('server')}
      connection={EXAMPLE}
      reconnecting={false}
      agentsOn={[]}
      startOn={null}
      onBack={() => {}}
    />
  );

  const choice = dialog().querySelector<HTMLElement>('[data-testid="connect-level-choice"]')!;
  const readBtn = choice.querySelector<HTMLButtonElement>('button[aria-label="Read only"]')!;
  const writeBtn = choice.querySelector<HTMLButtonElement>('button[aria-label="Read and write"]')!;
  expect(readBtn.getAttribute('aria-pressed')).toBe('true');
  expect(writeBtn.getAttribute('aria-pressed')).toBe('false');
  await act(async () => writeBtn.click());
  expect(writeBtn.getAttribute('aria-pressed')).toBe('true');
  await act(async () => readBtn.click());
  expect(choice.textContent).toContain('View what you can in Example, without changing it.');
  await act(async () => button(/^(connect|continue to) example/i, dialog())!.click());
  expect(switchServers.startServiceConnection).toHaveBeenCalledWith(
    'server',
    'example',
    {},
    'read'
  );
  expect(switchServers.startServiceConnection).toHaveBeenCalledOnce();
});

it('signs in again at the level connected at before', async () => {
  switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl: null });
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  await render(
    <ServiceConnectStep
      levels={['read', 'write']}
      calls={serverServiceCalls('server')}
      connection={{ ...EXAMPLE, status: 'needs_reauthorization', consent: 'read' }}
      reconnecting={false}
      agentsOn={[]}
      startOn={null}
      onBack={() => {}}
    />
  );

  const choice = dialog().querySelector<HTMLElement>('[data-testid="connect-level-choice"]')!;
  expect(choice.querySelector('button[aria-label="Read only"]')!.getAttribute('aria-pressed')).toBe(
    'true'
  );
  await act(async () => button(/^(connect|continue to) example/i, dialog())!.click());
  expect(switchServers.startServiceConnection).toHaveBeenCalledWith(
    'server',
    'example',
    {},
    'read'
  );
});

it('names the agents that moving a Read connection to Read and write lets write', async () => {
  await render(
    <ServiceConnectStep
      levels={['read', 'write']}
      calls={serverServiceCalls('server')}
      connection={{ ...EXAMPLE, status: 'connected', consent: 'read' }}
      reconnecting
      agentsOn={['helper', 'builder']}
      startOn={null}
      onBack={() => {}}
    />
  );

  const choice = dialog().querySelector<HTMLElement>('[data-testid="connect-level-choice"]')!;
  expect(choice.querySelector('button[aria-label="Read only"]')!.getAttribute('aria-pressed')).toBe(
    'true'
  );
  expect(choice.querySelector('[data-testid="connect-level-raises"]')).toBeNull();
  await act(async () =>
    choice.querySelector<HTMLButtonElement>('button[aria-label="Read and write"]')!.click()
  );
  expect(choice.querySelector('[data-testid="connect-level-raises"]')?.textContent).toBe(
    'helper and builder will be able to write as you. Turn it off for an agent first if it should only read.'
  );
});

it('asks no level where there is one to sign in at', async () => {
  await render(reconnectStep());
  expect(dialog().querySelector('[data-testid="connect-level-choice"]')).toBeNull();
});

it('asks nothing first of a service whose sign-in takes no choice', async () => {
  await render(reconnectStep());
  expect(dialog().querySelector('[data-slot="select-trigger"]')).toBeNull();
  expect(button(/^(connect|continue to) example/i, dialog())!.disabled).toBe(false);
});

it('connects through the sign-in as soon as the server has kept the account', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'connected',
    account: 'ada@example.test',
    error: null,
    warning: 'Access stays a while.',
  });
  const onConnected = vi.fn();
  await signIn(connectStep(onConnected));

  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Example connected/));
  expect(onConnected).toHaveBeenCalledWith('Access stays a while.');
  expect(dialog().querySelector('[role="status"]')?.textContent).toBe('Access stays a while.');
  expect(button(/^disconnect$/i, dialog())).toBeDefined();
  expect(closable()).toBe(true);
});

it('waits on the browser, and cannot be closed meanwhile', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  await signIn(connectStep());

  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Finish signing in in your browser/));
  expect(closable()).toBe(false);
  expect(button(/^cancel$/i, dialog())).toBeDefined();
  expect(dialog().textContent).not.toMatch(/allow-list/);
});

it('names the server’s callback to allow-list while a sign-in returns through it', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  await signIn(connectStep(), CALLBACK);

  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Finish signing in in your browser/));
  const help = dialog().querySelector('details');
  expect(help?.open).toBe(false);
  expect(help?.querySelector('summary')?.textContent).toBe('Example showed an error?');
  expect(help?.textContent).toContain('An admin at Example may need to allow this address first:');
  expect(help?.textContent).toContain(CALLBACK);
  expect(help?.querySelector(`button[aria-label="Copy ${CALLBACK}"]`)).not.toBeNull();
});

it('suggests what to check once the browser has been away a minute', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    switchServers.getServiceFlow.mockResolvedValue({
      status: 'pending',
      account: null,
      error: null,
      warning: null,
    });
    await signIn(connectStep());

    await act(async () => vi.advanceTimersByTimeAsync(59_000));
    expect(dialog().textContent).toMatch(/Finish signing in in your browser/);
    expect(dialog().textContent).not.toContain('showed an error');
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(dialog().textContent).toContain(
      'If Example showed an error, cancel, and ask the person who set up Example for Switch to check its redirect URI and scopes.'
    );
    expect(button(/^cancel$/i, dialog())).toBeDefined();
  } finally {
    vi.useRealTimers();
  }
});

it('waits a new minute for a sign-in started again after Cancel', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    switchServers.getServiceFlow.mockResolvedValue({
      status: 'pending',
      account: null,
      error: null,
      warning: null,
    });
    await signIn(connectStep());
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(dialog().textContent).toContain('showed an error');

    await act(async () => button(/^cancel$/i, dialog())!.click());
    switchServers.startServiceConnection.mockResolvedValue({ id: 'flow-2', callbackUrl: null });
    await act(async () => button(/^(connect|continue to) example/i, dialog())!.click());
    await act(async () => vi.advanceTimersByTimeAsync(59_000));
    expect(dialog().textContent).toMatch(/Finish signing in in your browser/);
    expect(dialog().textContent).not.toContain('showed an error');
  } finally {
    vi.useRealTimers();
  }
});

it('suggests nothing for a sign-in that came back before the minute', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  try {
    switchServers.getServiceFlow.mockResolvedValue({
      status: 'checking',
      account: null,
      error: null,
      warning: null,
    });
    await signIn(connectStep());

    await act(async () => vi.advanceTimersByTimeAsync(61_000));
    expect(dialog().textContent).toMatch(/Connecting Example/);
    expect(dialog().textContent).not.toContain('showed an error');
  } finally {
    vi.useRealTimers();
  }
});

it("shows the server's reason when it refuses the account, and lets the dialog close", async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'failed',
    account: null,
    error:
      'This Example account is already linked to another Switch user in this workspace. Remove that link first.',
    warning: null,
  });
  const onConnected = vi.fn();
  await signIn(connectStep(onConnected));

  await vi.waitFor(() =>
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain(
      'already linked to another Switch user'
    )
  );
  expect(onConnected).not.toHaveBeenCalled();
  expect(closable()).toBe(true);
  expect(button(/^cancel$/i, dialog())).toBeDefined();
  // The browser has nothing left to finish.
  expect(dialog().textContent).not.toMatch(/Finish signing in/);
});

it('offers a new sign-in on a connected service when it is opened to reconnect', async () => {
  await render(reconnectStep());

  expect(button(/^(connect|continue to) example/i, dialog())).toBeDefined();
  expect(switchServers.startServiceConnection).not.toHaveBeenCalled();
  expect(dialog().textContent).not.toContain('replaces this one');
  expect(dialog().textContent).toContain(
    'Switching Example accounts disables all agent access until re-enabled.'
  );
});

it('stops waiting on the browser once the vendor refused the sign-in', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'failed',
    account: null,
    error: 'Example refused the sign-in: Your identity provider refused this app.',
    warning: null,
  });
  await signIn(connectStep());

  await vi.waitFor(() =>
    expect(dialog().querySelector('[role="alert"]')?.textContent).toBe(
      'Example refused the sign-in: Your identity provider refused this app.'
    )
  );
  expect(dialog().textContent).not.toMatch(/Finish signing in in your browser/);
  expect(switchServers.getServiceFlow).toHaveBeenCalledOnce();
  expect(closable()).toBe(true);
});

it('counts a cancel of a sign-in the server already dropped as cancelled', async () => {
  switchServers.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  switchServers.cancelServiceConnection.mockRejectedValue(refusal(410, 'Sign-in not found.'));
  await signIn(connectStep());

  await vi.waitFor(() => expect(button(/^cancel$/i, dialog())).toBeDefined());
  await act(async () => button(/^cancel$/i, dialog())!.click());
  await vi.waitFor(() => expect(button(/^(connect|continue to) example/i, dialog())).toBeDefined());
  expect(dialog().querySelector('[role="alert"]')).toBeNull();
  expect(closable()).toBe(true);
});

const TOKEN = 'ddpat_ab12cd_SYNTHETICTOKENVALUE';
const PASTED_TOKEN = {
  method: 'token' as const,
  label: 'Personal access token',
  fields: [
    {
      name: 'pat',
      label: 'Personal access token',
      secret: true,
      help: 'Personal Settings, Access Tokens.',
      choices: null,
    },
  ],
  help_url: 'https://docs.datadoghq.com/account_management/personal-access-tokens/',
  create_url: null,
  tip: null,
  expires: 'vendor' as const,
  access_note: 'Reaches what your token allows.',
};
const PASTED_KEYS = {
  method: 'keys' as const,
  label: 'API and application keys',
  fields: [
    { name: 'api_key', label: 'API key', secret: true, help: null, choices: null },
    { name: 'application_key', label: 'Application key', secret: true, help: null, choices: null },
  ],
  help_url: 'https://docs.datadoghq.com/account_management/api-app-keys/',
  create_url: null,
  tip: null,
  expires: 'never' as const,
  access_note: 'Reaches what your keys allow.',
};
const PASTABLE: ConnectionCatalogEntry = {
  ...DATADOG,
  token_lifetime: 3600,
  paste: [PASTED_TOKEN, PASTED_KEYS],
};

function way(title: string): HTMLButtonElement | undefined {
  return [...dialog().querySelectorAll<HTMLButtonElement>('[role="radio"]')].find((row) =>
    row.textContent?.includes(title)
  );
}

/** Picks a way to connect in the chooser, and goes on to it. */
async function choose(title: string) {
  await act(async () => way(title)!.click());
  await act(async () => button(/^continue$/i, dialog())!.click());
}

function input(label: string): HTMLInputElement {
  const id = [...dialog().querySelectorAll('label')].find((l) => l.textContent === label)!.htmlFor;
  return dialog().querySelector<HTMLInputElement>(`#${id}`)!;
}

async function type(target: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(target, value);
    target.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

it('offers a token and keys under the sign-in, each with how long it lasts', async () => {
  await render(connectStep(() => {}, PASTABLE));

  await vi.waitFor(() => expect(way('Personal access token')).toBeDefined());
  expect(way('API and application keys')).toBeDefined();
  expect(way('Sign in with Datadog')!.getAttribute('aria-checked')).toBe('true');
  expect(way('Sign in with Datadog')!.textContent).toContain(
    'Expires: 1 hour, refreshed by Switch'
  );
  expect(way('Personal access token')!.textContent).toContain(
    'Expires: on the date you set in Datadog'
  );

  await choose('API and application keys');
  expect(input('API key').type).toBe('password');
  expect(input('Application key').type).toBe('password');
  expect(dialog().textContent).toContain('Never expires; only Datadog can revoke it');
  expect(dialog().textContent).toContain('Reaches what your keys allow.');
  expect(button(/How to make keys in Datadog/, dialog())).toBeDefined();
});

it('offers only the ways to paste the server lists', async () => {
  await render(connectStep(() => {}, { ...PASTABLE, paste: [PASTED_TOKEN] }));

  await vi.waitFor(() => expect(way('Personal access token')).toBeDefined());
  expect(way('API and application keys')).toBeUndefined();
});

it('pastes a token at the site picked, and is connected once the server keeps it', async () => {
  switchServers.connectServiceWithPaste.mockResolvedValue({
    warning: null,
    external_identity: 'ada@example.test',
    method: 'token',
    choices: { site: 'datadoghq.eu' },
  });
  const onConnected = vi.fn();
  await render(connectStep(onConnected, PASTABLE));
  await vi.waitFor(() => expect(way('Personal access token')).toBeDefined());
  await choose('Personal access token');

  // The site picker sits above what is pasted, as it does above the sign-in.
  const picker = dialog().querySelector<HTMLElement>('[aria-label="Datadog site"]')!;
  expect(
    picker.compareDocumentPosition(input('Personal access token')) &
      Node.DOCUMENT_POSITION_FOLLOWING
  ).toBeTruthy();
  expect(input('Personal access token').type).toBe('password');
  expect(dialog().textContent).toContain('Personal Settings, Access Tokens.');
  expect(dialog().textContent).toContain('Expires: on the date you set in Datadog');
  expect(dialog().textContent).toContain('Reaches what your token allows.');
  expect(dialog().textContent).not.toContain('Expires: 1 hour');
  expect(button(/How to make a token in Datadog/, dialog())).toBeDefined();
  expect(button(/^connect datadog/i, dialog())!.disabled).toBe(true);

  await type(input('Personal access token'), `  ${TOKEN} `);
  // Nothing is sent before the site is picked too.
  expect(button(/^connect datadog/i, dialog())!.disabled).toBe(true);
  await pick('Datadog site', 'datadoghq.eu');
  expect(button(/^connect datadog/i, dialog())!.disabled).toBe(false);
  await act(async () => button(/^connect datadog/i, dialog())!.click());

  expect(switchServers.connectServiceWithPaste).toHaveBeenCalledExactlyOnceWith(
    'server',
    'datadog',
    { method: 'token', fields: { pat: TOKEN }, choices: { site: 'datadoghq.eu' } }
  );
  expect(switchServers.startServiceConnection).not.toHaveBeenCalled();
  await vi.waitFor(() => expect(dialog().textContent).toMatch(/Datadog connected/));
  expect(onConnected).toHaveBeenCalledWith(null);
  expect(dialog().textContent).toContain('Reaches what your token allows.');
  expect(dialog().innerHTML).not.toContain(TOKEN);
});

it('goes back to the sign-in from the paste step, with the site still picked', async () => {
  await render(connectStep(() => {}, PASTABLE));
  await vi.waitFor(() => expect(way('Personal access token')).toBeDefined());
  await choose('Personal access token');
  await pick('Datadog site', 'us5.datadoghq.com');

  await act(async () => button(/^back$/i, dialog())!.click());

  expect(dialog().querySelector('label[for^="service-key-"]')).toBeNull();
  // The token stays picked, and the sign-in is a pick away.
  expect(way('Personal access token')!.getAttribute('aria-checked')).toBe('true');
  expect(button(/^continue$/i, dialog())).toBeDefined();
  expect(dialog().querySelector('[aria-label="Datadog site"]')?.textContent).toContain(
    'us5.datadoghq.com'
  );
  await act(async () => way('Sign in with Datadog')!.click());
  expect(button(/^continue to datadog/i, dialog())!.disabled).toBe(false);
});

it('forgets a typed token once the person goes back from the paste step', async () => {
  await render(connectStep(() => {}, PASTABLE));
  await vi.waitFor(() => expect(way('Personal access token')).toBeDefined());
  await choose('Personal access token');
  await type(input('Personal access token'), TOKEN);

  await act(async () => button(/^back$/i, dialog())!.click());
  await act(async () => button(/^continue$/i, dialog())!.click());

  expect(input('Personal access token').value).toBe('');
});

it('shows Switch’s refusal of what was pasted, on the paste step, with it cleared', async () => {
  switchServers.connectServiceWithPaste.mockRejectedValue(
    refusal(422, 'Datadog refused the pasted token, which may be wrong, revoked or expired.')
  );
  const onConnected = vi.fn();
  await render(
    connectStep(onConnected, { ...PASTABLE, choices: { site: 'datadoghq.com' } }, 'token')
  );
  await vi.waitFor(() => expect(input('Personal access token')).toBeDefined());
  await type(input('Personal access token'), TOKEN);
  await act(async () => button(/^connect datadog/i, dialog())!.click());

  await vi.waitFor(() =>
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain(
      'Datadog refused the pasted token, which may be wrong, revoked or expired.'
    )
  );
  expect(onConnected).not.toHaveBeenCalled();
  expect(input('Personal access token').value).toBe('');
  expect(closable()).toBe(true);
});

it('opens on the paste step to paste a new token in place of one Datadog refused', async () => {
  await render(
    connectStep(
      () => {},
      {
        ...PASTABLE,
        status: 'needs_reauthorization',
        method: 'token',
        choices: { site: 'datadoghq.eu' },
        reconnect_code: 'token_refused',
        reconnect_reason: 'Datadog refused the pasted token. Paste a new one.',
      },
      'token'
    )
  );

  await vi.waitFor(() => expect(input('Personal access token')).toBeDefined());
  expect(dialog().querySelector('[aria-label="Datadog site"]')?.textContent).toContain(
    'datadoghq.eu'
  );
  await act(async () => button(/^back$/i, dialog())!.click());
  expect(dialog().textContent).toContain('Datadog refused the pasted token. Paste a new one.');
});
