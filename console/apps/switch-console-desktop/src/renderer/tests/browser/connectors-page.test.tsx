/**
 * The Connectors page of the workspace in scope: its grid shows the
 * workspace's catalog, a service that cannot be used here says so, and a
 * catalog that cannot be read shows the real error with a way to retry
 * rather than an empty grid. A profile shows the truth after a disconnect,
 * made in the page's workspace: the page is re-read before the dialog
 * closes, and a re-read that fails says so on the profile. A connection made
 * with a pasted token says what the token reaches in place of a level, and
 * one the vendor refused offers to paste a new one. An app that is not set
 * up is offered to whoever the server says may set it up, at the page the
 * server's dashboard keeps it on.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, useEffect, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { userEvent } from 'vitest/browser';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import { RpcError, serializeRpcError } from '@shared/lib/ipc/rpc-error';

const workspaces = vi.hoisted(() => ({
  getServiceConnections: vi.fn(),
  getConnectionAgents: vi.fn(),
  disconnectService: vi.fn(),
  getGitHubConnection: vi.fn(),
  setServiceGrant: vi.fn(),
  removeServiceGrant: vi.fn(),
  setWorkspaceService: vi.fn(),
  connectServiceWithPaste: vi.fn(),
  checkServiceGrant: vi.fn(),
  dropServiceGrantRepositories: vi.fn(),
  inspectCustomConnector: vi.fn(),
  testCustomConnector: vi.fn(),
  fetchCustomConnectorIcon: vi.fn(),
  createCustomConnector: vi.fn(),
  updateCustomConnector: vi.fn(),
  removeCustomConnector: vi.fn(),
  getCustomConnectorTools: vi.fn(),
}));
const switchServers = vi.hoisted(() => ({
  openGitHubInstallation: vi.fn(),
  openGatewayPage: vi.fn(),
  connectorAppManagement: vi.fn(),
}));
const modalHost = vi.hoisted(() => ({
  show: (_id: string, _args: unknown): void => {
    throw new Error('No modal host is mounted.');
  },
}));
const opened = vi.hoisted(() => vi.fn(async (_url: string, _failure: string) => true));

vi.mock('@renderer/lib/open-external', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@renderer/lib/open-external')>()),
  openExternalUrl: opened,
}));
const featureFlags = vi.hoisted(() => ({
  get: vi.fn(async () => ({
    success: true,
    data: {
      serverId: 'server',
      flags: { service_connections: true, custom_connectors: true },
      fetchedAt: 1,
      error: null,
    },
  })),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    workspaces,
    featureFlags,
    switchServers,
    userChanges: { watch: async () => false, unwatch: async () => {} },
  },
}));

vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    idOnServerInScope: () => 'workspace',
    onServerInScope: () => ({ id: 'workspace', tenantId: 't1' }),
    byId: () => ({ id: 'workspace', name: 'Acme' }),
  },
}));

const admin = vi.hoisted(() => ({ administers: false, operator: false }));

vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  administersWorkspaceInScope: () => admin.administers || admin.operator,
  operatesServer: () => admin.operator,
}));

const server = vi.hoisted(() => ({ managed: false, servesGateway: false, listed: true }));

vi.mock('@renderer/features/switch-servers/server-gateway', () => ({
  servesWebGateway: () => server.servesGateway,
}));

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    get servers() {
      if (!server.listed) return [];
      return [
        {
          id: 'server',
          name: 'Dev Server',
          url: 'https://switch.example.com',
          dashboardUrl: null,
          managed: server.managed,
          managementKind: 'local',
        },
      ];
    },
    isConnected: () => true,
    statusFor: () => undefined,
  },
}));

/** Stands in for the app's navigation: a card opens its profile by navigating. */
const navigation = vi.hoisted(() => {
  let params: Record<string, string | undefined> = { serverId: 'server' };
  let view = 'connectors';
  const listeners = new Set<() => void>();
  return {
    params: () => params,
    view: () => view,
    navigate: (to: string, next?: Record<string, string | undefined>) => {
      view = to;
      params = { serverId: 'server', ...next };
      for (const listener of listeners) listener();
    },
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    reset: () => {
      view = 'connectors';
      params = { serverId: 'server' };
    },
  };
});

vi.mock('@renderer/lib/layout/navigation-provider', async () => {
  const { useSyncExternalStore } = await import('react');
  return {
    useNavigate: () => ({ navigate: navigation.navigate }),
    useParams: () => ({
      params: useSyncExternalStore(navigation.subscribe, navigation.params),
      setParams: () => {},
    }),
  };
});

vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: (id: string) => (args: unknown) => modalHost.show(id, args),
  useModalContext: () => ({ setCloseGuard: () => {} }),
}));

import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import {
  type ConnectStart,
  ConnectServiceModal,
} from '@renderer/features/connectors/connect-service-modal';
import { connectorsView } from '@renderer/features/connectors/connectors-view';
import {
  AddCustomConnectorDialog,
  EditCustomConnectorDialog,
  RemoveCustomConnectorDialog,
} from '@renderer/features/connectors/custom-connector-dialogs';
import { DisconnectServiceDialog } from '@renderer/features/connectors/disconnect-dialog';
import { FixGitHubAccessDialog } from '@renderer/features/connectors/fix-github-access-dialog';
import type { GrantReach } from '@shared/core/switch-servers/service-grants';

type DisconnectArgs = {
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  onSuccess?: (result: unknown) => void;
};

type ConnectArgs = {
  serverId: string;
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  startAt: ConnectStart;
  onConnected: (warning: string | null) => void;
  onClose: () => void;
};

/**
 * Stands in for the modal renderer: shows the disconnect dialog, or the
 * connect dialog, once the profile asks for it.
 */
function ModalHost() {
  const [shown, setShown] = useState<{ id: string; args: unknown } | null>(null);
  useEffect(() => {
    modalHost.show = (id, args) => setShown({ id, args });
  }, []);
  if (shown?.id === 'connectServiceModal') {
    const connect = shown.args as ConnectArgs;
    return (
      <Dialog open>
        <DialogContent>
          <ConnectServiceModal
            serverId={connect.serverId}
            workspaceId={connect.workspaceId}
            connection={connect.connection}
            startAt={connect.startAt}
            onConnected={connect.onConnected}
            onSuccess={() => {}}
            onClose={() => {
              setShown(null);
              connect.onClose();
            }}
          />
        </DialogContent>
      </Dialog>
    );
  }
  if (shown?.id === 'fixGitHubAccessModal') {
    const fix = shown.args as {
      workspaceId: string;
      agentId: string;
      agentName: string;
      reach: GrantReach;
      onReconnect: () => void;
    };
    return (
      <Dialog open>
        <DialogContent>
          <FixGitHubAccessDialog
            {...fix}
            onSuccess={() => setShown(null)}
            onClose={() => setShown(null)}
          />
        </DialogContent>
      </Dialog>
    );
  }
  if (shown?.id === 'addCustomConnectorModal') {
    const add = shown.args as {
      workspaceId: string;
      admin: boolean;
      onSuccess: (added: ConnectionCatalogEntry) => void;
    };
    return (
      <Dialog open>
        <DialogContent>
          <AddCustomConnectorDialog
            workspaceId={add.workspaceId}
            admin={add.admin}
            onSuccess={(added) => {
              setShown(null);
              add.onSuccess(added);
            }}
            onClose={() => setShown(null)}
          />
        </DialogContent>
      </Dialog>
    );
  }
  if (shown?.id === 'editCustomConnectorModal') {
    const edit = shown.args as Parameters<typeof EditCustomConnectorDialog>[0];
    return (
      <Dialog open>
        <DialogContent>
          <EditCustomConnectorDialog
            workspaceId={edit.workspaceId}
            connection={edit.connection}
            onSuccess={() => setShown(null)}
            onClose={() => setShown(null)}
          />
        </DialogContent>
      </Dialog>
    );
  }
  if (shown?.id === 'removeCustomConnectorModal') {
    const remove = shown.args as DisconnectArgs;
    return (
      <Dialog open>
        <DialogContent>
          <RemoveCustomConnectorDialog
            workspaceId={remove.workspaceId}
            connection={remove.connection}
            onSuccess={(result) => {
              setShown(null);
              remove.onSuccess?.(result);
            }}
            onClose={() => setShown(null)}
          />
        </DialogContent>
      </Dialog>
    );
  }
  if (shown?.id !== 'disconnectServiceModal') return null;
  const args = shown.args as DisconnectArgs;
  return (
    <Dialog open>
      <DialogContent>
        <DisconnectServiceDialog
          workspaceId={args.workspaceId}
          connection={args.connection}
          onSuccess={(result) => {
            setShown(null);
            args.onSuccess?.(result);
          }}
          onClose={() => setShown(null)}
        />
      </DialogContent>
    </Dialog>
  );
}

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

const CATALOG = [
  entry({ slug: 'atlassian', name: 'Atlassian', status: 'connected', external_identity: 'ada' }),
  entry({ slug: 'example', name: 'Example' }),
  entry({ slug: 'linear', name: 'Linear', enabled: false, status: 'coming_soon' }),
  entry({
    slug: 'github',
    name: 'GitHub',
    connectable: false,
    unavailable_reason: 'GitHub is not set up on this server.',
  }),
];

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  navigation.reset();
  admin.administers = false;
  admin.operator = false;
  server.managed = false;
  server.servesGateway = false;
  server.listed = true;
  for (const mock of Object.values(workspaces)) mock.mockReset();
  for (const mock of Object.values(switchServers)) mock.mockReset();
  workspaces.getConnectionAgents.mockResolvedValue([]);
  opened.mockClear();
  switchServers.connectorAppManagement.mockResolvedValue({ canManage: null, inDashboard: null });
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Panel = connectorsView.MainPanel;
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <Panel />
        <ModalHost />
      </QueryClientProvider>
    )
  );
  return container;
}

function button(name: RegExp, within: ParentNode): HTMLButtonElement | undefined {
  return [...within.querySelectorAll('button')].find((b) => name.test(b.textContent ?? ''));
}

function grid(page: HTMLElement): HTMLElement | null {
  return page.querySelector<HTMLElement>(
    '[role="group"][aria-label="Connectors"]:not([data-slot="toggle-group"])'
  );
}

function comingSoonGrid(page: HTMLElement): HTMLElement | null {
  return page.querySelector<HTMLElement>('[role="group"][aria-label="Coming soon connectors"]');
}

it("shows the workspace's catalog, everything on Discover and what the person has on Yours", async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await render();

  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  expect(workspaces.getServiceConnections).toHaveBeenCalledWith('workspace');
  expect(page.querySelector('button[aria-label="Discover"]')?.getAttribute('aria-pressed')).toBe(
    'true'
  );
  expect(button(/^Example/, grid(page)!)).toBeDefined();
  expect(page.querySelector('button[aria-label="Connect Example"]')).not.toBeNull();
  expect(button(/^Linear/, grid(page)!)).toBeUndefined();
  expect(comingSoonGrid(page)?.textContent).toContain('Linear');
  expect(comingSoonGrid(page)?.querySelector('button')).toBeNull();
  expect(page.querySelector('#connectors-coming-soon')?.textContent).toMatch(/^Coming soon/);

  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Yours"]')!.click());
  await vi.waitFor(() => expect(button(/^Example/, grid(page)!)).toBeUndefined());
  expect(button(/^Atlassian/, grid(page)!)).toBeDefined();
  expect(page.querySelector('[aria-label="Atlassian connected"]')).not.toBeNull();

  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Discover"]')!.click());
  await vi.waitFor(() => expect(button(/^Example/, grid(page)!)).toBeDefined());
  expect(page.querySelector('[aria-label="Atlassian connected"]')).not.toBeNull();
});

it("lists the ones that can't be used here in a separate section below the usable ones", async () => {
  workspaces.getServiceConnections.mockResolvedValue([
    entry({ slug: 'atlassian', name: 'Atlassian', workspace_enabled: false }),
    entry({
      slug: 'github',
      name: 'GitHub',
      connectable: false,
      unavailable_reason: 'Not set up.',
    }),
    entry({ slug: 'example', name: 'Example' }),
    entry({ slug: 'linear', name: 'Linear', enabled: false, status: 'coming_soon' }),
  ]);
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  const readyNames = [...grid(page)!.querySelectorAll('button')]
    .map((b) => b.textContent ?? '')
    .filter((text) => /^(Atlassian|GitHub|Example)/.test(text))
    .map((text) => text.match(/^(Atlassian|GitHub|Example)/)![1]);
  expect(readyNames).toEqual(['Example']);
  const setupGrid = page.querySelector<HTMLElement>(
    '[role="group"][aria-label="Connectors needing setup"]'
  );
  expect(setupGrid).not.toBeNull();
  const blockedNames = [...setupGrid!.querySelectorAll('button')]
    .map((b) => b.textContent ?? '')
    .filter((text) => /^(Atlassian|GitHub|Example)/.test(text))
    .map((text) => text.match(/^(Atlassian|GitHub|Example)/)![1]);
  expect(blockedNames).toEqual(['Atlassian', 'GitHub']);
  expect(comingSoonGrid(page)?.textContent).toContain('Linear');
});

it('stays on the tab the person picks', async () => {
  const unconnected = CATALOG.map((item) =>
    item.status === 'connected' ? { ...item, status: 'not_connected' as const } : item
  );
  workspaces.getServiceConnections.mockResolvedValue(unconnected);
  const page = await render();

  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  const pressed = (name: string) =>
    page.querySelector(`button[aria-label="${name}"]`)?.getAttribute('aria-pressed');
  expect(pressed('Discover')).toBe('true');
  expect(button(/^Example/, grid(page)!)).toBeDefined();

  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Yours"]')!.click());
  await vi.waitFor(() => expect(pressed('Yours')).toBe('true'));
  expect(page.textContent).toContain('You have not connected anything yet.');
});

it('marks a service the server cannot use with its reason, without offering to connect it', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Discover"]')!.click());

  const setupGrid = () =>
    page.querySelector<HTMLElement>('[role="group"][aria-label="Connectors needing setup"]');
  await vi.waitFor(() => expect(button(/^GitHub/, setupGrid()!)).toBeDefined());
  expect(button(/^GitHub/, setupGrid()!)!.textContent).toMatch(/Unavailable/);
  expect(button(/^GitHub/, setupGrid()!)!.textContent).toContain(
    'GitHub is not set up on this server.'
  );
  expect(page.querySelector('button[aria-label="Connect GitHub"]')).toBeNull();
});

const pressed = (page: HTMLElement, name: string) =>
  page.querySelector(`button[aria-label="${name}"]`)?.getAttribute('aria-pressed');

async function search(page: HTMLElement, text: string): Promise<void> {
  const input = page.querySelector<HTMLInputElement>('input[aria-label="Search connectors"]')!;
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    set.call(input, text);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function openYours(): Promise<HTMLElement> {
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Yours"]')!.click());
  await vi.waitFor(() => expect(pressed(page, 'Yours')).toBe('true'));
  return page;
}

it('ends Yours with a way to the rest of the catalog on Discover', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await openYours();

  const more = button(/^Browse all connectors$/, grid(page)!);
  expect(more).toBeDefined();
  await act(async () => more!.click());
  await vi.waitFor(() => expect(pressed(page, 'Discover')).toBe('true'));
  expect(button(/^Example/, grid(page)!)).toBeDefined();
});

it('shows no trailing card when Discover has nothing more', async () => {
  workspaces.getServiceConnections.mockResolvedValue(
    CATALOG.filter((item) => item.status !== 'coming_soon').map((item) => ({
      ...item,
      status: 'connected' as const,
    }))
  );
  const page = await openYours();
  expect(button(/Browse all connectors/, grid(page)!)).toBeUndefined();
});

it('says what Discover has when a search on Yours matches nothing connected', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await openYours();

  await search(page, 'github');
  await vi.waitFor(() =>
    expect(page.textContent).toContain('None of your connectors match “github”.')
  );
  expect(page.textContent).not.toContain('No connector matches');
  await act(async () => button(/^Search Discover for/, page)!.click());
  await vi.waitFor(() => expect(pressed(page, 'Discover')).toBe('true'));
  expect(page.querySelector<HTMLInputElement>('input[aria-label="Search connectors"]')!.value).toBe(
    'github'
  );
  expect(button(/^GitHub/, grid(page)!)).toBeDefined();
});

it('offers the search on Discover when Yours has some matches too', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await openYours();

  // Every fixture says "Example access": Atlassian on Yours, the rest on Discover.
  await search(page, 'access');
  await vi.waitFor(() =>
    expect(button(/^Search Discover for “access”$/, grid(page)!)).toBeDefined()
  );
  expect(button(/^Atlassian/, grid(page)!)).toBeDefined();
});

it('says no connector matches only when nothing anywhere does', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await openYours();

  await search(page, 'zzz');
  await vi.waitFor(() => expect(page.textContent).toContain('No connector matches “zzz”.'));
  expect(button(/^Search Discover for/, page)).toBeUndefined();
});

it('keeps the badge of a connection that needs attention on Yours', async () => {
  workspaces.getServiceConnections.mockResolvedValue([
    ...CATALOG,
    entry({ slug: 'datadog', name: 'Datadog', status: 'needs_reauthorization' }),
  ]);
  const page = await openYours();
  await vi.waitFor(() => expect(button(/^Datadog/, grid(page)!)).toBeDefined());
  expect(button(/^Datadog/, grid(page)!)!.textContent).toMatch(/reauthori|Reconnect|sign in/i);
});

it('says when a search on Yours finds only a coming soon service on Discover', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await openYours();

  await search(page, 'linear');
  await vi.waitFor(() =>
    expect(page.textContent).toContain('None of your connectors match “linear”.')
  );
  await act(async () => button(/^Search Discover for/, page)!.click());
  await vi.waitFor(() => expect(comingSoonGrid(page)?.textContent).toContain('Linear'));
});

it('offers a way to Discover from an empty Yours', async () => {
  workspaces.getServiceConnections.mockResolvedValue(
    CATALOG.map((item) =>
      item.status === 'connected' ? { ...item, status: 'not_connected' as const } : item
    )
  );
  const page = await openYours();
  await vi.waitFor(() =>
    expect(page.textContent).toContain('You have not connected anything yet.')
  );
  await act(async () => button(/^Browse all connectors$/, page)!.click());
  await vi.waitFor(() => expect(pressed(page, 'Discover')).toBe('true'));
});

const NOT_SET_UP = entry({
  slug: 'example',
  name: 'Example',
  connectable: false,
  unavailable_reason: 'Example is not set up on this server.',
  unavailable_code: 'app_not_set_up',
});

async function discover(catalog: ConnectionCatalogEntry[]): Promise<HTMLElement> {
  workspaces.getServiceConnections.mockResolvedValue(catalog);
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Discover"]')!.click());
  await vi.waitFor(() => expect(button(/^Example/, grid(page)!)).toBeDefined());
  return page;
}

it("offers the server's operator to set up an app that is not set up, on the card and the profile", async () => {
  admin.operator = true;
  const page = await discover([NOT_SET_UP]);

  expect(button(/^Example/, grid(page)!)!.textContent).toMatch(/Needs setup/);
  const setUp = page.querySelector<HTMLButtonElement>('button[aria-label="Set up Example"]');
  expect(setUp).not.toBeNull();
  await act(async () => setUp!.click());
  expect(navigation.view()).toBe('settings');
  expect(navigation.params()).toEqual({
    serverId: 'server',
    tab: 'connector-apps',
    app: 'example',
  });

  navigation.navigate('connectors', { connector: 'example' });
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Example'));
  expect(button(/^Connect Example$/, page)).toBeUndefined();
  await act(async () => button(/^Set up$/, page)!.click());
  expect(navigation.view()).toBe('settings');
  expect(navigation.params()).toEqual({
    serverId: 'server',
    tab: 'connector-apps',
    app: 'example',
  });
});

it('sends Set up to Connector apps in Settings for a server Console does not list', async () => {
  admin.operator = true;
  server.servesGateway = true;
  server.listed = false;
  const page = await discover([NOT_SET_UP]);

  await act(async () =>
    page.querySelector<HTMLButtonElement>('button[aria-label="Set up Example"]')!.click()
  );
  expect(switchServers.openGatewayPage).not.toHaveBeenCalled();
  expect(navigation.view()).toBe('settings');
  expect(navigation.params()).toEqual({
    serverId: 'server',
    tab: 'connector-apps',
    app: 'example',
  });
});

it("opens the gateway's connector apps under Platform on a server that does not say who may set them up", async () => {
  admin.operator = true;
  server.servesGateway = true;
  const page = await discover([NOT_SET_UP]);
  expect(switchServers.connectorAppManagement).toHaveBeenCalledWith('workspace');
  const connectorApps = {
    serverId: 'server',
    url: 'https://switch.example.com/platform/connectors',
  };

  await act(async () =>
    page.querySelector<HTMLButtonElement>('button[aria-label="Set up Example"]')!.click()
  );
  expect(switchServers.openGatewayPage).toHaveBeenCalledWith(connectorApps);
  expect(navigation.view()).toBe('connectors');

  navigation.navigate('connectors', { connector: 'example' });
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Example'));
  await act(async () => button(/^Set up$/, page)!.click());
  expect(switchServers.openGatewayPage).toHaveBeenCalledTimes(2);
  expect(switchServers.openGatewayPage).toHaveBeenLastCalledWith(connectorApps);
  expect(navigation.view()).toBe('connectors');
});

it('offers Set up to an org admin the server says may, in Organization settings', async () => {
  admin.administers = true;
  server.servesGateway = true;
  switchServers.connectorAppManagement.mockResolvedValue({ canManage: true, inDashboard: true });
  const page = await discover([NOT_SET_UP]);
  const connectorApps = {
    serverId: 'server',
    url: 'https://switch.example.com/settings/org/connector-apps?workspace=t1',
  };

  expect(button(/^Example/, grid(page)!)!.textContent).toMatch(/Needs setup/);
  await act(async () =>
    page.querySelector<HTMLButtonElement>('button[aria-label="Set up Example"]')!.click()
  );
  expect(switchServers.openGatewayPage).toHaveBeenCalledWith(connectorApps);

  navigation.navigate('connectors', { connector: 'example' });
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Example'));
  await act(async () => button(/^Set up$/, page)!.click());
  expect(switchServers.openGatewayPage).toHaveBeenCalledTimes(2);
  expect(switchServers.openGatewayPage).toHaveBeenLastCalledWith(connectorApps);
});

it("sends anyone else on a one-organization server to their organization's admin", async () => {
  server.servesGateway = true;
  switchServers.connectorAppManagement.mockResolvedValue({ canManage: false, inDashboard: true });
  const page = await discover([NOT_SET_UP]);
  const organizationAdmin =
    'An admin of your organization sets it up in Organization settings › Connector apps.';

  const card = button(/^Example/, grid(page)!)!;
  expect(card.textContent).toMatch(/Unavailable/);
  expect(card.textContent).toContain(organizationAdmin);
  expect(card.textContent).not.toContain('switch-connector-apps');
  expect(page.querySelector('button[aria-label="Set up Example"]')).toBeNull();
  expect(switchServers.openGatewayPage).not.toHaveBeenCalled();
});

it('names the command, with no Set up, to anyone the server says may not set apps up', async () => {
  admin.administers = true;
  server.servesGateway = true;
  switchServers.connectorAppManagement.mockResolvedValue({ canManage: false, inDashboard: false });
  const page = await discover([NOT_SET_UP]);
  const command =
    'Whoever runs your Switch server sets up its app with the switch-connector-apps command, where Switch runs.';

  const card = button(/^Example/, grid(page)!)!;
  expect(card.textContent).toMatch(/Unavailable/);
  expect(card.textContent).toContain(command);
  expect(page.querySelector('button[aria-label="Set up Example"]')).toBeNull();

  await act(async () => card.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Example'));
  expect(page.textContent).toContain(command);
  expect(button(/^Set up$/, page)).toBeUndefined();
  expect(switchServers.openGatewayPage).not.toHaveBeenCalled();
});

it('says when it cannot check who may set apps up, and leaves Set up to the operator', async () => {
  admin.operator = true;
  server.servesGateway = true;
  switchServers.connectorAppManagement.mockRejectedValue(new Error('session read failed'));
  const page = await discover([NOT_SET_UP]);

  expect(page.textContent).toContain("Couldn't check who can set up connector apps");
  expect(page.textContent).toContain('session read failed');
  await act(async () =>
    page.querySelector<HTMLButtonElement>('button[aria-label="Set up Example"]')!.click()
  );
  expect(switchServers.openGatewayPage).toHaveBeenCalledWith({
    serverId: 'server',
    url: 'https://switch.example.com/platform/connectors',
  });

  switchServers.connectorAppManagement.mockResolvedValue({ canManage: true, inDashboard: true });
  await act(async () => button(/^Retry$/, page)!.click());
  await vi.waitFor(() =>
    expect(page.textContent).not.toContain("Couldn't check who can set up connector apps")
  );
});

it('tells anyone else who sets the app up, with no button to press', async () => {
  admin.administers = true;
  const page = await discover([NOT_SET_UP]);

  const card = button(/^Example/, grid(page)!)!;
  expect(card.textContent).toMatch(/Unavailable/);
  expect(card.textContent).toContain('Ask whoever runs your Switch server to set it up.');
  expect(card.textContent).not.toContain('Switch dashboard');
  expect(page.querySelector('button[aria-label="Set up Example"]')).toBeNull();
  expect(page.querySelector('button[aria-label="Connect Example"]')).toBeNull();

  await act(async () => card.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Example'));
  expect(button(/^Set up$/, page)).toBeUndefined();
  expect(button(/^Connect Example$/, page)).toBeUndefined();
});

it("says GitHub can't work on a server without https, and offers this computer's sign-in instead", async () => {
  admin.operator = true;
  server.managed = true;
  const github = entry({
    slug: 'github',
    name: 'GitHub',
    connectable: false,
    unavailable_reason: "GitHub can't be used on this server.",
    unavailable_code: 'needs_https',
  });
  workspaces.getServiceConnections.mockResolvedValue([github]);
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Discover"]')!.click());
  await vi.waitFor(() => expect(button(/^GitHub/, grid(page)!)).toBeDefined());

  const card = button(/^GitHub/, grid(page)!)!;
  expect(card.textContent).toMatch(/Unavailable/);
  expect(card.textContent).toContain("this computer's own GitHub sign-in");
  expect(page.querySelector('button[aria-label="Set up GitHub"]')).toBeNull();
  expect(page.querySelector('button[aria-label="Connect GitHub"]')).toBeNull();
});

it('lets a workspace admin turn on a service the workspace has off, from its card', async () => {
  admin.administers = true;
  const off = entry({ slug: 'example', name: 'Example', workspace_enabled: false });
  workspaces.setWorkspaceService.mockResolvedValue({
    slug: 'example',
    enabled: true,
    warning: null,
  });
  const page = await discover([off]);

  const turnOn = page.querySelector<HTMLButtonElement>('button[aria-label="Turn on Example"]');
  expect(turnOn).not.toBeNull();
  workspaces.getServiceConnections.mockResolvedValue([{ ...off, workspace_enabled: true }]);
  await act(async () => turnOn!.click());

  expect(workspaces.setWorkspaceService).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: 'example',
    enabled: true,
  });
  await vi.waitFor(() =>
    expect(page.querySelector('button[aria-label="Connect Example"]')).not.toBeNull()
  );
});

it('tells a member to ask a workspace admin about a service the workspace has off', async () => {
  const page = await discover([
    entry({ slug: 'example', name: 'Example', workspace_enabled: false }),
  ]);

  expect(button(/^Example/, grid(page)!)!.textContent).toContain(
    'Ask a workspace admin to turn it on.'
  );
  expect(page.querySelector('button[aria-label="Turn on Example"]')).toBeNull();
});

it('offers an admin no Turn on for a service the organization locked off', async () => {
  admin.administers = true;
  const page = await discover([
    entry({
      slug: 'example',
      name: 'Example',
      workspace_enabled: false,
      organization_locked: true,
    }),
  ]);

  expect(button(/^Example/, grid(page)!)!.textContent).toContain('Set by your organization.');
  expect(page.querySelector('button[aria-label="Turn on Example"]')).toBeNull();
});

it('shows the real error when the catalog cannot be read, with Retry', async () => {
  workspaces.getServiceConnections.mockRejectedValue(
    new RpcError(
      serializeRpcError(
        Object.assign(new Error('Switch gateway returned 404'), {
          name: 'GatewayError',
          kind: 'http',
          status: 404,
          detail: 'Not Found',
        })
      )
    )
  );
  const page = await render();

  await vi.waitFor(() =>
    expect(page.querySelector('[role="alert"]')?.textContent).toContain(
      'Could not load the connectors. (HTTP 404: Not Found)'
    )
  );
  expect(grid(page)).toBeNull();

  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  await act(async () => button(/^retry$/i, page)!.click());
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
});

/** The catalog and agents as the server answers before and after Atlassian is disconnected. */
function serveDisconnect(): void {
  let connected = true;
  workspaces.getServiceConnections.mockImplementation(async () =>
    CATALOG.map((item) =>
      item.slug === 'atlassian' && !connected
        ? { ...item, status: 'not_connected', external_identity: null }
        : item
    )
  );
  workspaces.getConnectionAgents.mockImplementation(async () => [
    { agent_id: 'm1', name: 'M1', granted: connected, grant: null, addressing_open: false },
  ]);
  workspaces.disconnectService.mockImplementation(async () => {
    connected = false;
    return { warning: null };
  });
}

async function openAtlassian(page: HTMLElement): Promise<void> {
  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Atlassian'));
  await vi.waitFor(() =>
    expect(page.querySelector('[role="list"][aria-label="Agents"]')?.textContent).toContain('M1')
  );
}

async function disconnect(page: HTMLElement): Promise<void> {
  await act(async () => button(/^Disconnect$/, page)!.click());
  const dialog = () => document.querySelector<HTMLElement>('[data-slot="dialog-content"]');
  await vi.waitFor(() => expect(dialog()?.textContent).toContain('M1 loses Atlassian.'));
  await act(async () => button(/^Disconnect$/, dialog()!)!.click());
  await vi.waitFor(() => expect(dialog()).toBeNull());
}

it('shows the warning a disconnect gives, with the page it names as a link', async () => {
  serveDisconnect();
  const page_url = 'https://vendor.example.test/settings/tokens';
  workspaces.disconnectService.mockResolvedValue({
    warning: `Switch cannot revoke it. Delete it there: ${page_url}`,
  });
  const page = await render();
  await openAtlassian(page);

  await act(async () => button(/^Disconnect$/, page)!.click());
  const dialog = () => document.querySelector<HTMLElement>('[data-slot="dialog-content"]');
  await vi.waitFor(() => expect(dialog()?.textContent).toContain('M1 loses Atlassian.'));
  await act(async () => button(/^Disconnect$/, dialog()!)!.click());
  await vi.waitFor(() => expect(dialog()?.querySelector('a')?.getAttribute('href')).toBe(page_url));
  // Shown without its scheme, and with hyphens a line cannot end at.
  expect(dialog()!.querySelector('a')!.textContent).toBe('vendor.example.test/settings/tokens');
});

it('offers Connect on the profile after a disconnect, made in the workspace shown', async () => {
  serveDisconnect();
  const page = await render();
  await openAtlassian(page);

  await disconnect(page);
  expect(workspaces.disconnectService).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: 'atlassian',
  });
  expect(button(/^Connect Atlassian$/, page)).toBeDefined();
  expect(button(/^Disconnect$/, page)).toBeUndefined();
  expect(page.textContent).not.toContain('Connected as ada');
  expect(page.textContent).toContain('None of your agents use Atlassian yet.');
  expect(page.querySelector('[role="list"][aria-label="Agents"]')).toBeNull();
});

it('says on the profile when re-reading the catalog fails, with Retry', async () => {
  serveDisconnect();
  const page = await render();
  await openAtlassian(page);
  const serve = workspaces.getServiceConnections.getMockImplementation()!;
  workspaces.getServiceConnections.mockRejectedValue(new Error('Switch is down.'));

  await disconnect(page);
  await vi.waitFor(() =>
    expect(page.querySelector('[role="alert"]')?.textContent).toContain(
      'Could not load the connectors.'
    )
  );

  workspaces.getServiceConnections.mockImplementation(serve);
  await act(async () => button(/^retry$/i, page)!.click());
  await vi.waitFor(() => expect(button(/^Connect Atlassian$/, page)).toBeDefined());
  expect(page.querySelector('[role="alert"]')).toBeNull();
});

it('points a connection others replace at them, offering only to disconnect it', async () => {
  workspaces.getServiceConnections.mockResolvedValue(
    CATALOG.map((item) =>
      item.slug === 'atlassian' ? { ...item, replaced_by: ['example'] } : item
    )
  );
  const page = await render();
  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  const card = button(/^Atlassian/, grid(page)!)!.closest('li, article, div')?.textContent;
  expect(card).toContain('Legacy');
  expect(card).toContain('Now separate connectors. Yours keeps working.');
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Atlassian'));

  const notice = page.querySelector<HTMLElement>('[data-testid="replaced-by-notice"]')!;
  expect(notice.textContent).toContain('Atlassian is now separate connectors');
  expect(notice.textContent).toContain(
    'Your Atlassian sign-in keeps working until you disconnect it.'
  );
  expect(button(/^(Connect Atlassian|Reconnect)/, page)).toBeUndefined();
  expect(button(/^Disconnect$/, page)).toBeDefined();
  await act(async () => button(/^Example$/, notice)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Example'));
});

it('says a lapsed connection others replace stopped working, and offers no way to reconnect it', async () => {
  workspaces.getServiceConnections.mockResolvedValue(
    CATALOG.map((item) =>
      item.slug === 'atlassian'
        ? { ...item, replaced_by: ['example'], status: 'needs_reauthorization' as const }
        : item
    )
  );
  const page = await render();
  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  const card = button(/^Atlassian/, grid(page)!)!.closest('li, article, div')?.textContent;
  expect(card).toContain('Now separate connectors. Yours stopped working; connect them instead.');
  expect(card).not.toContain('keeps working');
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Atlassian'));

  const notice = page.querySelector<HTMLElement>('[data-testid="replaced-by-notice"]')!;
  expect(notice.textContent).toContain(
    "Your Atlassian sign-in stopped working, and it can't be reconnected."
  );
  expect(page.textContent).not.toContain('Connect again.');
  expect(button(/^(Connect Atlassian|Reconnect)/, page)).toBeUndefined();
  expect(button(/^Disconnect$/, page)).toBeDefined();
});

it('marks a connector that reaches less than the whole service, on its card and profile', async () => {
  const limit = 'Reaches only files created through this connection.';
  workspaces.getServiceConnections.mockResolvedValue(
    CATALOG.map((item) => (item.slug === 'atlassian' ? { ...item, access_limit: limit } : item))
  );
  const page = await render();
  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  const card = button(/^Atlassian/, grid(page)!)!.closest('li, article, div')?.textContent;
  expect(card).toContain('Limited');
  expect(card).toContain(limit);
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Atlassian'));
  expect(page.textContent).toContain('Limited');
  expect(page.textContent).toContain(limit);
});

/** The paragraphs under General on Atlassian's profile, with `note` as its agent access note. */
async function generalNotes(note: string | null): Promise<string[]> {
  workspaces.getServiceConnections.mockResolvedValue(
    CATALOG.map((item) => (item.slug === 'atlassian' ? { ...item, agent_access_note: note } : item))
  );
  const page = await render();
  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Atlassian'));
  const general = [...page.querySelectorAll('section')].find(
    (section) => section.querySelector('h2')?.textContent === 'General'
  )!;
  return [...general.querySelectorAll(':scope > p')].map((p) => p.textContent ?? '');
}

it("shows a service's agent access note on its profile", async () => {
  expect(await generalNotes('Agents have Atlassian for up to an hour.')).toEqual([
    'Agents have Atlassian for up to an hour.',
  ]);
});

it('shows no agent access note on the profile of a service without one', async () => {
  expect(await generalNotes(null)).toEqual([]);
});

it("shows GitHub's repositories on its profile, and adds an agent with them", async () => {
  workspaces.getServiceConnections.mockResolvedValue([
    entry({
      slug: 'github',
      name: 'GitHub',
      status: 'connected',
      external_identity: 'ada',
      pass_through: false,
    }),
  ]);
  workspaces.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    login: 'ada',
    install_url: 'https://github.com/apps/example/installations/new',
    installations: [
      {
        id: 7,
        account: 'ada',
        repositories: [
          { id: 1, name: 'ada/one' },
          { id: 2, name: 'ada/two' },
        ],
      },
    ],
  });
  workspaces.getConnectionAgents.mockResolvedValue([
    { agent_id: 'm1', name: 'M1', granted: false, grant: null, addressing_open: false },
  ]);
  workspaces.setServiceGrant.mockResolvedValue(null);
  const page = await render();

  await vi.waitFor(() => expect(button(/^GitHub/, grid(page)!)).toBeDefined());
  await act(async () => button(/^GitHub/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('GitHub'));
  // General says what Switch reaches, with the way to change it on GitHub.
  await vi.waitFor(() => expect(page.textContent).toContain('2 repositories on ada'));
  expect(page.textContent).toContain('Switch can reach');
  expect(button(/^Choose repositories/, page)).toBeUndefined();
  await act(async () => button(/^Manage on GitHub/, page)!.click());
  expect(switchServers.openGitHubInstallation).toHaveBeenCalledWith('server');

  // Adding an agent: choose it, then the repositories it can use.
  await act(async () => button(/^Add agent$/, page)!.click());
  await vi.waitFor(() => expect(button(/M1/, page)).toBeDefined());
  await act(async () => button(/M1/, page)!.click());
  await vi.waitFor(() => expect(page.textContent).toContain('Repositories M1 can use'));
  expect(page.textContent).toContain('0 of 2 selected');
  const add = () => button(/^Add M1$/, page)!;
  expect(add().disabled).toBe(true);
  const box = (name: string) =>
    [...page.querySelectorAll('label')]
      .find((label) => label.textContent === name)!
      .querySelector<HTMLElement>('[role="checkbox"]')!;
  await act(async () => box('ada/two').click());
  await vi.waitFor(() => expect(page.textContent).toContain('1 of 2 selected'));
  await vi.waitFor(() => expect(add().disabled).toBe(false));
  await act(async () => add().click());
  expect(workspaces.setServiceGrant).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    agentId: 'm1',
    service: 'github',
    access: 'read',
    resources: { installation_id: 7, repository_ids: [2] },
  });
});

it('says on a card what a GitHub grant goes without, and opens where that is added', async () => {
  const reach: GrantReach = {
    state: 'ok',
    checked_at: '2026-12-01T09:00:00Z',
    repositories: [{ id: 1, name: 'ada/repo-1', state: 'ok', reason: null, fix_url: null }],
  };
  const withheld = [
    {
      permission: 'issues',
      level: 'write' as const,
      given: null,
      missing_from: 'installation' as const,
      account: 'ada',
      url: 'https://github.com/settings/installations/7',
    },
  ];
  workspaces.getServiceConnections.mockResolvedValue([
    entry({
      slug: 'github',
      name: 'GitHub',
      status: 'connected',
      external_identity: 'ada',
      pass_through: false,
    }),
  ]);
  workspaces.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    login: 'ada',
    install_url: null,
    installations: [{ id: 7, account: 'ada', repositories: [{ id: 1, name: 'ada/repo-1' }] }],
  });
  workspaces.getConnectionAgents.mockResolvedValue([
    {
      agent_id: 'm1',
      name: 'M1',
      granted: true,
      grant: {
        access: 'write',
        resources: { installation_id: 7, repository_ids: [1] },
        reach,
        withheld_permissions: withheld,
      },
      addressing_open: false,
    },
  ]);
  workspaces.checkServiceGrant.mockResolvedValue({
    service: 'github',
    name: 'GitHub',
    access: 'write',
    resources: {},
    summary: '',
    reach,
    withheld_permissions: withheld,
  });
  const page = await render();

  await vi.waitFor(() => expect(button(/^GitHub/, grid(page)!)).toBeDefined());
  await act(async () => button(/^GitHub/, grid(page)!)!.click());
  const line = () => page.querySelector<HTMLElement>('[data-testid="connector-agent-withheld-m1"]');
  await vi.waitFor(() => expect(line()?.textContent).toBe('No Issues for nowReview on GitHub'));
  expect(line()!.title).toContain("ada hasn't accepted it for the Switch GitHub App yet");
  expect(page.querySelector('[data-testid="connector-agent-warning-m1"]')).toBeNull();
  await act(async () => button(/^Review on GitHub$/, line()!)!.click());
  expect(opened).toHaveBeenCalledWith(
    'https://github.com/settings/installations/7',
    'Could not open GitHub'
  );
});

it('marks GitHub grants that fall short, and fixes one from its card', async () => {
  const repository = (id: number, missing: string | null) => ({
    id,
    name: `ada/repo-${id}`,
    state: missing ? ('missing' as const) : ('ok' as const),
    reason: missing,
    fix_url:
      missing === 'not_in_installation' ? 'https://github.com/settings/installations/7' : null,
  });
  const reach = (missing: boolean): GrantReach => ({
    state: missing ? 'partial' : 'ok',
    checked_at: '2026-12-01T09:00:00Z',
    repositories: [repository(1, null), repository(2, missing ? 'not_in_installation' : null)],
  });
  const grant = (missing: boolean) => ({
    access: 'write' as const,
    resources: { installation_id: 7, repository_ids: [1, 2] },
    reach: reach(missing),
  });
  workspaces.getServiceConnections.mockResolvedValue([
    entry({
      slug: 'github',
      name: 'GitHub',
      status: 'connected',
      external_identity: 'ada',
      pass_through: false,
    }),
  ]);
  workspaces.getGitHubConnection.mockResolvedValue({
    status: 'connected',
    login: 'ada',
    install_url: null,
    installations: [{ id: 7, account: 'ada', repositories: [{ id: 1, name: 'ada/repo-1' }] }],
  });
  workspaces.getConnectionAgents.mockResolvedValue([
    { agent_id: 'm1', name: 'M1', granted: true, grant: grant(true), addressing_open: false },
    { agent_id: 'm2', name: 'M2', granted: true, grant: grant(false), addressing_open: false },
    {
      agent_id: 'm3',
      name: 'M3',
      granted: true,
      grant: grant(false),
      account_changed: true,
      addressing_open: false,
    },
  ]);
  workspaces.checkServiceGrant.mockResolvedValue({
    service: 'github',
    name: 'GitHub',
    access: 'write',
    resources: {},
    summary: '',
    reach: reach(true),
  });
  workspaces.dropServiceGrantRepositories.mockResolvedValue({
    service: 'github',
    name: 'GitHub',
    access: 'write',
    resources: {},
    summary: '',
    reach: { ...reach(false), repositories: [repository(1, null)] },
  });
  const page = await render();

  await vi.waitFor(() => expect(button(/^GitHub/, grid(page)!)).toBeDefined());
  await act(async () => button(/^GitHub/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('GitHub'));
  const status = (id: string) =>
    page.querySelector(`[data-testid="connector-agent-warning-${id}"]`)?.textContent;
  await vi.waitFor(() =>
    expect(status('m1')).toBe('Partial access · 1 of 2 repositoriesFix access')
  );
  expect(status('m3')).toBe('No access · granted as another GitHub accountFix access');
  // A card with nothing to fix says nothing more.
  expect(status('m2')).toBeUndefined();
  expect(page.querySelector('[data-testid="grants-fix-banner"]')?.textContent).toBe(
    "2 of your agents can't reach everything they were granted on GitHub.Use Fix access on each one."
  );
  // The grants are checked with GitHub as the page opens.
  await vi.waitFor(() =>
    expect(workspaces.checkServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'm1',
      service: 'github',
    })
  );

  const card = page.querySelector('[data-testid="connector-agent-warning-m1"]')!;
  await act(async () => button(/^Fix access$/, card)!.click());
  const row = () => document.querySelector('[data-testid="missing-repository-2"]');
  await vi.waitFor(() => expect(row()?.textContent).toContain('ada/repo-2'));
  expect(row()!.textContent).toContain(
    'The App is installed on ada, but not given this repository.'
  );
  await act(async () => button(/^Add on GitHub/, row()!)!.click());
  expect(opened).toHaveBeenCalledWith(
    'https://github.com/settings/installations/7',
    'Could not open GitHub'
  );
  await act(async () => button(/^Drop$/, row()!)!.click());
  expect(row()!.textContent).toContain("Drop it from M1's grant? You can grant it again later.");
  expect(workspaces.dropServiceGrantRepositories).not.toHaveBeenCalled();
  await act(async () => button(/^Drop$/, row()!)!.click());
  expect(workspaces.dropServiceGrantRepositories).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    agentId: 'm1',
    service: 'github',
    repositoryIds: [2],
  });
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('M1 reaches every repository it was granted.')
  );
});

it('drops what turning an agent off said once agents are being added again', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  workspaces.getConnectionAgents.mockResolvedValue([
    { agent_id: 'm1', name: 'M1', granted: true, addressing_open: false },
  ]);
  workspaces.removeServiceGrant.mockResolvedValue('Agents no longer have access.');
  const page = await render();

  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  const off = () =>
    page.querySelector<HTMLButtonElement>('button[aria-label="Turn Atlassian off for M1"]');
  await vi.waitFor(() => expect(off()).not.toBeNull());
  workspaces.getConnectionAgents.mockResolvedValue([
    { agent_id: 'm1', name: 'M1', granted: false, addressing_open: false },
  ]);
  await act(async () => off()!.click());
  await vi.waitFor(() => expect(page.textContent).toContain('Agents no longer have access.'));

  await act(async () => button(/^Add agent$/, page)!.click());
  await vi.waitFor(() =>
    expect(page.querySelector('input[aria-label="Search agents to add"]')).not.toBeNull()
  );
  expect(page.textContent).not.toContain('Agents no longer have access.');
});

it('says only that the person has no agents when there are none to add', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  const page = await render();

  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  await act(async () => button(/^Atlassian/, grid(page)!)!.click());
  await vi.waitFor(() => expect(button(/^Add agent$/, page)).toBeDefined());
  await act(async () => button(/^Add agent$/, page)!.click());

  await vi.waitFor(() =>
    expect(page.querySelector('input[aria-label="Search agents to add"]')).not.toBeNull()
  );
  expect(page.textContent).toContain('You have no agents in this workspace yet.');
  expect(page.textContent).not.toContain('Every one of your agents');
});

it('shows a connection the workspace has switched off as off, not as connected', async () => {
  workspaces.getServiceConnections.mockResolvedValue([
    entry({ slug: 'atlassian', name: 'Atlassian', status: 'connected', workspace_enabled: false }),
  ]);
  const page = await render();

  await vi.waitFor(() => expect(button(/^Atlassian/, grid(page)!)).toBeDefined());
  expect(page.querySelector('[aria-label="Atlassian connected"]')).toBeNull();
  expect(button(/^Atlassian/, grid(page)!)!.textContent).toContain('Off in this workspace');
  expect(button(/^Atlassian/, grid(page)!)!.textContent).toContain(
    'Ask a workspace admin to turn it on.'
  );
});

it('offers an admin the way to the workspace switches, and nobody else', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  let page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  expect(button(/Manage in Settings/, page)).toBeUndefined();
  expect(page.querySelector('button[aria-label="Workspace"]')).toBeNull();
  await act(async () => root!.unmount());
  root = null;
  container!.remove();

  admin.administers = true;
  page = await render();
  await vi.waitFor(() => expect(button(/Manage in Settings/, page)).toBeDefined());
  await act(async () => button(/Manage in Settings/, page)!.click());
  expect(navigation.view()).toBe('settings');
  expect(navigation.params()).toEqual({ serverId: 'server', tab: 'connectors' });
});

const PASTED_TOKEN = {
  method: 'token' as const,
  label: 'Personal access token',
  fields: [
    { name: 'pat', label: 'Personal access token', secret: true, help: null, choices: null },
  ],
  help_url: null,
  create_url: null,
  tip: null,
  expires: 'vendor' as const,
  access_note: 'Reaches what your token allows.',
};
const PASTED = entry({
  slug: 'datadog',
  name: 'Datadog',
  status: 'connected',
  sign_in_choices: [
    {
      name: 'site',
      label: 'Datadog site',
      secret: false,
      help: null,
      choices: ['datadoghq.com', 'datadoghq.eu'],
    },
  ],
  paste: [PASTED_TOKEN],
  method: 'token',
  access_note: 'Reaches what your token allows.',
  external_identity: 'ada@example.test',
  choices: { site: 'datadoghq.eu' },
  consent: 'write',
});

async function openDatadog(catalog: ConnectionCatalogEntry[]): Promise<HTMLElement> {
  workspaces.getServiceConnections.mockResolvedValue(catalog);
  const page = await render();
  await vi.waitFor(() => expect(button(/^Datadog/, grid(page)!)).toBeDefined());
  await act(async () => button(/^Datadog/, grid(page)!)!.click());
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Datadog'));
  return page;
}

it('says what a pasted token reaches and how long it lasts, in place of its level', async () => {
  const page = await openDatadog([PASTED]);

  const header = page.querySelector('header')!;
  expect(header.textContent).toContain('Connected with ada@example.test · datadoghq.eu');
  expect(header.textContent).toContain(
    'Reaches what your token allows. Expires: on the date you set in Datadog.'
  );
  expect(header.textContent).not.toMatch(/Read and write|· Read/);
  expect(page.textContent).toContain('Personal access token');
});

it('says why Datadog refused a pasted token, and pastes a new one at the same site', async () => {
  workspaces.connectServiceWithPaste.mockResolvedValue({
    warning: null,
    external_identity: 'ada@example.test',
    method: 'token',
    choices: { site: 'datadoghq.eu' },
  });
  const refused = {
    ...PASTED,
    status: 'needs_reauthorization' as const,
    reconnect_code: 'token_refused',
    reconnect_reason: 'Datadog refused the pasted token. Paste a new one.',
  };
  workspaces.getServiceConnections.mockResolvedValue([refused]);
  const page = await render();
  await vi.waitFor(() => expect(button(/^Datadog/, grid(page)!)).toBeDefined());
  expect(button(/^Datadog/, grid(page)!)!.textContent).toContain(
    'Datadog refused the pasted token. Paste a new one.'
  );
  await act(async () => button(/^Datadog/, grid(page)!)!.click());
  await vi.waitFor(() => expect(button(/^Paste a new one$/, page)).toBeDefined());
  expect(button(/^Reconnect$/, page)).toBeUndefined();

  await act(async () => button(/^Paste a new one$/, page)!.click());
  const dialog = () => document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
  await vi.waitFor(() => expect(dialog().querySelector('input[type="password"]')).not.toBeNull());
  expect(dialog().querySelector('[aria-label="Datadog site"]')?.textContent).toContain(
    'datadoghq.eu'
  );
  const field = dialog().querySelector<HTMLInputElement>('input[type="password"]')!;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(field, 'SYNTHETIC-NEW-TOKEN');
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => button(/^Connect Datadog/, dialog())!.click());

  expect(workspaces.connectServiceWithPaste).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: 'datadog',
    method: 'token',
    fields: { pat: 'SYNTHETIC-NEW-TOKEN' },
    choices: { site: 'datadoghq.eu' },
  });
});

it('asks for a connection made before Datadog asked for a site to be made again', async () => {
  const page = await openDatadog([
    {
      ...PASTED,
      status: 'needs_reauthorization',
      method: 'keys',
      access_note: 'Reaches what your keys allow.',
      choices: {},
      external_identity: 'Datadog key · datadoghq.eu',
      reconnect_code: 'choices_missing',
      reconnect_reason: 'Datadog was connected before it asked for a site. Connect it again.',
    },
  ]);

  expect(page.textContent).toContain(
    'Datadog was connected before it asked for a site. Connect it again.'
  );
  expect(button(/^Reconnect$/, page)).toBeDefined();
  expect(button(/^Paste a new one$/, page)).toBeUndefined();
});

it('says what a pasted token reaches only while it works', async () => {
  const page = await openDatadog([
    {
      ...PASTED,
      status: 'needs_reauthorization',
      reconnect_code: 'token_refused',
      reconnect_reason: 'Datadog refused the pasted token. Paste a new one.',
    },
  ]);

  expect(page.querySelector('header')!.textContent).not.toContain(
    'Reaches what your token allows.'
  );
});

it('offers a connector request on Discover only, opening the issue form', async () => {
  const page = await discover(CATALOG);

  const request = button(/^Request a connector$/, page);
  expect(request).toBeDefined();
  await act(async () => request!.click());
  expect(opened).toHaveBeenCalledWith(
    'https://github.com/sandbox-quantum/switch/issues/new?template=connector_request.yml',
    'Could not open the connector request form'
  );

  await act(async () => page.querySelector<HTMLElement>('button[aria-label="Yours"]')!.click());
  await vi.waitFor(() => expect(pressed(page, 'Yours')).toBe('true'));
  expect(button(/^Request a connector$/, page)).toBeUndefined();
});

const CUSTOM: NonNullable<ConnectionCatalogEntry['custom']> = {
  audience: 'personal',
  added_by: { id: 'u1', name: 'Ada' },
  added_at: '2026-12-01T10:00:00Z',
  url: 'https://mcp.acme.example/mcp',
  header_name: null,
  header_prefix: null,
  icon_data_url: null,
  can_edit: true,
  can_change_audience: false,
};

const ACME = entry({
  slug: 'custom-0a1b2c3d',
  name: 'Acme',
  category: 'Data',
  description: 'Public tools.',
  auth_type: 'none',
  status: 'connected',
  custom: CUSTOM,
});

function dialog(): HTMLElement | null {
  return document.querySelector<HTMLElement>('[data-slot="dialog-content"]');
}

it('lists custom connectors first among the supported ones', async () => {
  workspaces.getServiceConnections.mockResolvedValue([...CATALOG, ACME]);
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  const first = grid(page)!.querySelector('button')?.textContent ?? '';
  expect(first).toMatch(/^Acme/);
  expect(first).toContain('CustomOnly you');
});

it('offers no Add custom connector on a server with custom_connectors off', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  featureFlags.get.mockResolvedValueOnce({
    success: true,
    data: {
      serverId: 'server',
      flags: { service_connections: true, custom_connectors: false },
      fetchedAt: 1,
      error: null,
    },
  });
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());
  expect(button(/^Add custom connector$/, page)).toBeUndefined();
});

it('adds a custom connector that takes no sign-in, testing it first, then opens its page with Add agent open and its tools', async () => {
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  workspaces.fetchCustomConnectorIcon.mockResolvedValue(null);
  workspaces.inspectCustomConnector.mockResolvedValue({
    url: 'https://mcp.acme.example/mcp',
    suggested_name: 'Acme',
    auth_type: 'none',
    suggested_description: null,
    icon_data_url: null,
  });
  workspaces.testCustomConnector.mockResolvedValue({
    tools: [{ name: 'read_wiki', description: '', changes_data: false }],
    sign_in_ready: null,
  });
  workspaces.createCustomConnector.mockImplementation(async () => {
    workspaces.getServiceConnections.mockResolvedValue([...CATALOG, ACME]);
    return ACME;
  });
  workspaces.getCustomConnectorTools.mockResolvedValue([
    { name: 'read_wiki', description: '', changes_data: false },
    { name: 'ask_question', description: '', changes_data: true },
  ]);
  const page = await render();
  await vi.waitFor(() => expect(grid(page)).not.toBeNull());

  await act(async () => button(/^Add custom connector$/, page)!.click());
  await vi.waitFor(() => expect(dialog()?.textContent).toContain('Add a custom connector'));
  const field = (label: string) =>
    [...dialog()!.querySelectorAll('label')]
      .find((each) => each.textContent === label)!
      .closest('[data-slot="field"]')!
      .querySelector('input')!;
  await userEvent.fill(field('Connector URL'), 'https://mcp.acme.example/mcp');
  expect(button(/^Add connector$/, dialog()!)).toBeUndefined();
  await act(async () => button(/^Check connector$/, dialog()!)!.click());
  await vi.waitFor(() => expect(button(/^Add connector$/, dialog()!)).toBeDefined());
  expect(button(/^Test connector$/, dialog()!)).toBeUndefined();
  await act(async () => dialog()!.querySelector<HTMLElement>('button[aria-label="None"]')!.click());
  await userEvent.fill(field('Name'), 'Acme');
  await act(async () => button(/^Add connector$/, dialog()!)!.click());

  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Acme'));
  expect(workspaces.createCustomConnector).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    connector: {
      url: 'https://mcp.acme.example/mcp',
      auth_type: 'none',
      header_name: null,
      header_prefix: null,
      api_key: null,
      name: 'Acme',
      description: '',
      category: null,
      links: null,
      icon_data_url: null,
      audience: 'personal',
    },
  });
  expect(workspaces.testCustomConnector).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    auth: {
      url: 'https://mcp.acme.example/mcp',
      auth_type: 'none',
      header_name: null,
      header_prefix: null,
      api_key: null,
    },
  });
  await vi.waitFor(() =>
    expect(page.querySelector('input[aria-label="Search agents to add"]')).not.toBeNull()
  );
  const tools = () => page.querySelector<HTMLElement>('section[aria-label="Tools"]');
  await vi.waitFor(() => expect(tools()?.textContent).toContain('ask_question'));
  expect(tools()!.textContent).toContain('1 tool changes data. They are marked.');
  expect(workspaces.getCustomConnectorTools).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: 'custom-0a1b2c3d',
  });
  expect(button(/^Edit$/, page)).toBeDefined();
  expect(button(/^Remove$/, page)).toBeDefined();
});

it('edits a custom connector and saves only what reads', async () => {
  workspaces.getServiceConnections.mockResolvedValue([ACME]);
  workspaces.getCustomConnectorTools.mockResolvedValue([]);
  workspaces.updateCustomConnector.mockResolvedValue(ACME);
  navigation.navigate('connectors', { connector: ACME.slug });
  const page = await render();
  await vi.waitFor(() => expect(button(/^Edit$/, page)).toBeDefined());

  await act(async () => button(/^Edit$/, page)!.click());
  await vi.waitFor(() => expect(dialog()?.textContent).toContain('Edit Acme'));
  const name = [...dialog()!.querySelectorAll('label')]
    .find((each) => each.textContent === 'Name')!
    .closest('[data-slot="field"]')!
    .querySelector('input')!;
  await userEvent.fill(name, 'Acme Wiki');
  await act(async () => button(/^Save$/, dialog()!)!.click());
  await vi.waitFor(() => expect(dialog()).toBeNull());
  expect(workspaces.updateCustomConnector).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: ACME.slug,
    edit: {
      name: 'Acme Wiki',
      description: 'Public tools.',
      category: 'Data',
      links: null,
      icon_data_url: null,
    },
  });
});

it('removes a custom connector once confirmed, saying what Switch could not revoke', async () => {
  workspaces.getServiceConnections.mockResolvedValue([ACME]);
  workspaces.getCustomConnectorTools.mockResolvedValue([]);
  const warning = 'Switch has forgotten the Acme key but cannot revoke it.';
  workspaces.removeCustomConnector.mockImplementation(async () => {
    workspaces.getServiceConnections.mockResolvedValue([]);
    return [warning];
  });
  navigation.navigate('connectors', { connector: ACME.slug });
  const page = await render();
  await vi.waitFor(() => expect(button(/^Remove$/, page)).toBeDefined());

  await act(async () => button(/^Remove$/, page)!.click());
  await vi.waitFor(() => expect(dialog()?.textContent).toContain('Remove Acme?'));
  await act(async () => button(/^Remove$/, dialog()!)!.click());
  await vi.waitFor(() => expect(dialog()?.textContent).toContain('Acme is removed'));
  expect(dialog()!.textContent).toContain(warning);
  expect(workspaces.removeCustomConnector).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    service: ACME.slug,
  });
  await act(async () => button(/^Done$/, dialog()!)!.click());
  expect(navigation.params().connector).toBeUndefined();
});

it("offers no Edit or Remove on a custom connector to someone who didn't add it", async () => {
  workspaces.getServiceConnections.mockResolvedValue([
    { ...ACME, status: 'not_connected', custom: { ...CUSTOM, can_edit: false } },
  ]);
  navigation.navigate('connectors', { connector: ACME.slug });
  const page = await render();
  await vi.waitFor(() => expect(page.querySelector('h1')?.textContent).toBe('Acme'));
  expect(page.textContent).toContain('Connect Acme to see its tools.');
  expect(button(/^Edit$/, page)).toBeUndefined();
  expect(button(/^Remove$/, page)).toBeUndefined();
  expect(workspaces.getCustomConnectorTools).not.toHaveBeenCalled();
});
