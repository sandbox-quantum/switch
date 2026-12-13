/**
 * Connecting from a Connectors profile, in the profile's workspace: the modal
 * opens the step the catalog entry calls for, a key form for a key service,
 * GitHub's own step for GitHub, one confirmation for a custom connector that
 * takes no credentials, and the generic sign-in otherwise. A service
 * whose agents are added from its page closes the dialog as soon as the server
 * has kept the sign-in, handing the warning on; a refusal keeps the dialog open
 * with the reason.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';

const switchServers = vi.hoisted(() => ({
  getGitHubConnection: vi.fn(),
}));
const workspaces = vi.hoisted(() => ({
  getConnectionAgents: vi.fn(),
  setServiceGrant: vi.fn(),
  startServiceConnection: vi.fn(),
  getServiceFlow: vi.fn(),
  connectServiceWithPaste: vi.fn(),
  connectCustomConnector: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers, workspaces },
}));

vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useModalContext: () => ({ setCloseGuard: () => {} }),
}));

import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { ConnectServiceModal } from '@renderer/features/connectors/connect-service-modal';

function entry(overrides: Partial<ConnectionCatalogEntry>): ConnectionCatalogEntry {
  return {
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
    pass_through: true,
    grant_levels: false,
    levels_from_vendor: false,
    token_lifetime: 3600,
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
    workspace_enabled: true,
    organization_locked: false,
    custom: null,
    ...overrides,
  };
}

const KEYED = entry({
  slug: 'datadog',
  name: 'Datadog',
  auth_type: 'api_key',
  key: {
    fields: [{ name: 'api_key', label: 'API key', secret: true, help: null, choices: null }],
    help_url: null,
  },
});

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  for (const mock of [...Object.values(switchServers), ...Object.values(workspaces)])
    mock.mockReset();
  workspaces.getConnectionAgents.mockResolvedValue([
    { agent_id: 'm1', name: 'M1', granted: false, addressing_open: false },
    { agent_id: 'm2', name: 'M2', granted: false, addressing_open: true },
  ]);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(
  connection: ConnectionCatalogEntry,
  onConnected: (warning: string | null) => void = () => {},
  onClose: () => void = () => {}
): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <Dialog open>
          <DialogContent>
            <ConnectServiceModal
              serverId="server"
              workspaceId="workspace"
              connection={connection}
              startAt="connect"
              onConnected={onConnected}
              onSuccess={() => {}}
              onClose={onClose}
            />
          </DialogContent>
        </Dialog>
      </QueryClientProvider>
    )
  );
  return document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
}

function button(name: RegExp, within: ParentNode): HTMLButtonElement | undefined {
  return [...within.querySelectorAll('button')].find((b) => name.test(b.textContent ?? ''));
}

it('opens a key service on its key form', async () => {
  const modal = await render(KEYED);

  expect(modal.querySelector('[aria-label="Datadog key"]')).not.toBeNull();
  expect(workspaces.startServiceConnection).not.toHaveBeenCalled();
  expect(switchServers.getGitHubConnection).not.toHaveBeenCalled();
});

it('opens GitHub on its own step', async () => {
  switchServers.getGitHubConnection.mockResolvedValue({
    status: 'not_connected',
    install_url: 'https://github.com/apps/example/installations/new',
  });
  const modal = await render(entry({ slug: 'github', name: 'GitHub', pass_through: false }));

  await vi.waitFor(() => expect(button(/^connect github\s*$/i, modal)).toBeDefined());
  expect(switchServers.getGitHubConnection).toHaveBeenCalledWith('server');
});

it('goes straight to the sign-in for a service that asks nothing first', async () => {
  signsIn();
  workspaces.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  const modal = await render(entry({}));

  await vi.waitFor(() =>
    expect(workspaces.startServiceConnection).toHaveBeenCalledWith(
      expect.objectContaining({ service: 'example' })
    )
  );
  expect(workspaces.startServiceConnection).toHaveBeenCalledOnce();
  expect(modal.querySelector('[role="alert"]')).toBeNull();
  expect(modal.querySelector('[aria-label="Example key"]')).toBeNull();
  expect(switchServers.getGitHubConnection).not.toHaveBeenCalled();
});

it('connects a custom connector that takes no credentials in one step, then closes', async () => {
  workspaces.connectCustomConnector.mockResolvedValue(undefined);
  const onConnected = vi.fn();
  const onClose = vi.fn();
  const modal = await render(
    entry({ slug: 'custom-0a1b2c3d', name: 'Acme CRM', auth_type: 'none' }),
    onConnected,
    onClose
  );

  expect(workspaces.startServiceConnection).not.toHaveBeenCalled();
  await act(async () => button(/^connect acme crm/i, modal)!.click());
  expect(workspaces.connectCustomConnector).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: 'custom-0a1b2c3d',
  });
  expect(onConnected).toHaveBeenCalledWith(null);
  expect(onClose).toHaveBeenCalledOnce();
});

it('asks which level to sign in at where the entry offers more than one', async () => {
  const modal = await render(entry({ connect_levels: ['read', 'write'] }));
  await vi.waitFor(() =>
    expect(modal.querySelector('[data-testid="connect-level-choice"]')).not.toBeNull()
  );
});

it('asks no level where the entry offers none', async () => {
  signsIn();
  workspaces.getServiceFlow.mockResolvedValue({
    status: 'pending',
    account: null,
    error: null,
    warning: null,
  });
  const modal = await render(entry({}));
  await vi.waitFor(() => expect(workspaces.startServiceConnection).toHaveBeenCalledOnce());
  expect(modal.querySelector('[data-testid="connect-level-choice"]')).toBeNull();
  expect(modal.querySelector('[role="alert"]')).toBeNull();
});

/**
 * A sign-in through the browser starts: a service that asks nothing first
 * starts it as the step opens, and the flow then reads whatever
 * `getServiceFlow` answers. Called before `render`.
 */
function signsIn(): void {
  workspaces.startServiceConnection.mockResolvedValue({ id: 'flow-1', callbackUrl: null });
}

it('closes as soon as the server has kept the sign-in, handing the warning on', async () => {
  workspaces.getServiceFlow.mockResolvedValue({
    status: 'connected',
    account: 'ada@example.test',
    error: null,
    warning: 'Access stays a while.',
  });
  const onConnected = vi.fn();
  const onClose = vi.fn();
  signsIn();
  await render(entry({}), onConnected, onClose);

  await vi.waitFor(() => expect(onConnected).toHaveBeenCalledWith('Access stays a while.'));
  expect(onClose).toHaveBeenCalledOnce();
  expect(workspaces.setServiceGrant).not.toHaveBeenCalled();
});

const PASTABLE = entry({
  paste: [
    {
      method: 'token',
      label: 'Personal access token',
      fields: [
        { name: 'pat', label: 'Personal access token', secret: true, help: null, choices: null },
      ],
      help_url: null,
      create_url: null,
      tip: null,
      expires: 'vendor',
      access_note: 'Reaches what your token allows.',
    },
  ],
});

async function type(target: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(target, value);
    target.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

it('closes as soon as the server has kept a pasted token, handing the warning on', async () => {
  workspaces.connectServiceWithPaste.mockResolvedValue({
    warning: 'Some access may remain.',
    external_identity: 'ada@example.test',
    method: 'token',
    choices: {},
  });
  const onConnected = vi.fn();
  const onClose = vi.fn();
  const modal = await render(PASTABLE, onConnected, onClose);
  await act(async () =>
    [...modal.querySelectorAll<HTMLButtonElement>('[role="radio"]')]
      .find((row) => row.textContent?.includes('Personal access token'))!
      .click()
  );
  await act(async () => button(/^continue$/i, modal)!.click());
  await type(modal.querySelector<HTMLInputElement>('input[type="password"]')!, 'SYNTHETIC');
  await act(async () => button(/^(connect|continue to) example/i, modal)!.click());

  await vi.waitFor(() => expect(onConnected).toHaveBeenCalledWith('Some access may remain.'));
  expect(workspaces.connectServiceWithPaste).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: 'example',
    method: 'token',
    fields: { pat: 'SYNTHETIC' },
    choices: {},
  });
  expect(onClose).toHaveBeenCalledOnce();
  expect(workspaces.startServiceConnection).not.toHaveBeenCalled();
});

it('stays open with the reason when the server refuses the sign-in', async () => {
  workspaces.getServiceFlow.mockResolvedValue({
    status: 'failed',
    account: null,
    error: 'Example is switched off for this workspace.',
    warning: null,
  });
  const onConnected = vi.fn();
  const onClose = vi.fn();
  signsIn();
  const modal = await render(entry({}), onConnected, onClose);

  await vi.waitFor(() =>
    expect(modal.querySelector('[role="alert"]')?.textContent).toContain(
      'Example is switched off for this workspace.'
    )
  );
  expect(onConnected).not.toHaveBeenCalled();
  expect(onClose).not.toHaveBeenCalled();
  expect(modal.querySelector('[data-slot="dialog-close"]')).not.toBeNull();
});
