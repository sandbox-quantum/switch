/**
 * The Connectors page and a connector's profile as Console draws them, from
 * the shared connector tiles, catalog and profile parts: Discover's sections
 * and cards for an admin, each card's one control, and a connected service's
 * profile with its facts and agents. Each case saves a screenshot under the
 * app's gitignored `build/acceptance/connectors/`.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';

const workspaces = vi.hoisted(() => ({
  getServiceConnections: vi.fn(),
  getServiceConnectionsCatalog: vi.fn(),
  getConnectionAgents: vi.fn(),
  setWorkspaceService: vi.fn(),
}));
const navigation = vi.hoisted(() => ({
  params: { serverId: 'server' } as Record<string, string | undefined>,
  navigate: vi.fn(),
}));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    workspaces,
    featureFlags: {
      get: async () => ({
        success: true,
        data: {
          serverId: 'server',
          flags: { service_connections: true },
          fetchedAt: 1,
          error: null,
        },
      }),
    },
    switchServers: { connectorAppManagement: async () => ({ canManage: null, inDashboard: null }) },
    userChanges: { watch: async () => false, unwatch: async () => {} },
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    idOnServerInScope: () => 'workspace',
    onServerInScope: () => ({ id: 'workspace', tenantId: 't1' }),
  },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  administersWorkspaceInScope: () => true,
  operatesServer: () => false,
}));
vi.mock('@renderer/features/switch-servers/server-gateway', () => ({
  servesWebGateway: () => false,
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    servers: [
      {
        id: 'server',
        name: 'Dev Server',
        url: 'https://switch.example.com',
        dashboardUrl: null,
        managed: false,
        managementKind: 'local',
      },
    ],
    isConnected: () => true,
    statusFor: () => undefined,
  },
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: navigation.navigate }),
  useParams: () => ({ params: navigation.params, setParams: () => {} }),
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: () => () => {},
  useModalContext: () => ({ setCloseGuard: () => {} }),
}));

import '@renderer/index.css';
import { connectorsView } from '@renderer/features/connectors/connectors-view';
import { ThemeContext } from '@renderer/lib/providers/theme-provider';

const SHOTS = '../../../../build/acceptance/connectors';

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
  entry({
    slug: 'atlassian',
    name: 'Atlassian',
    category: 'Project management',
    description: 'Jira issues and Confluence pages.',
    publisher: 'Atlassian',
    links: {
      documentation: 'https://support.atlassian.com/rovo/',
      support: 'https://support.atlassian.com/',
      privacy: 'https://www.atlassian.com/legal/privacy-policy',
    },
    status: 'connected',
    external_identity: 'ada@example.com',
    consent: 'write',
  }),
  entry({
    slug: 'notion',
    name: 'Notion',
    category: 'Knowledge',
    description: 'Pages and databases in your Notion workspace.',
  }),
  entry({
    slug: 'sentry',
    name: 'Sentry',
    category: 'Monitoring',
    description: 'Issues and events from your Sentry projects.',
    workspace_enabled: false,
  }),
  entry({
    slug: 'github',
    name: 'GitHub',
    description: 'Repositories, pull requests and issues.',
    connectable: false,
    unavailable_reason: 'GitHub is not set up on this server.',
  }),
  entry({
    slug: 'linear',
    name: 'Linear',
    category: 'Project management',
    description: 'Issues and projects.',
    enabled: false,
    status: 'coming_soon',
  }),
];

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(async () => {
  await page.viewport(1200, 1100);
  navigation.params = { serverId: 'server' };
  navigation.navigate.mockReset();
  for (const mock of Object.values(workspaces)) mock.mockReset();
  workspaces.getServiceConnections.mockResolvedValue(CATALOG);
  workspaces.getServiceConnectionsCatalog.mockImplementation(async (workspaceId: string) => ({
    connections: await workspaces.getServiceConnections(workspaceId),
    categories: [],
  }));
  workspaces.getConnectionAgents.mockResolvedValue([
    { agent_id: 'reviewer', name: 'reviewer', granted: true, grant: null, addressing_open: false },
  ]);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLDivElement> {
  container = document.createElement('div');
  container.style.width = '1100px';
  container.style.height = '1000px';
  container.style.display = 'flex';
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Panel = connectorsView.MainPanel;
  await act(async () =>
    root!.render(
      <ThemeContext.Provider
        value={{
          theme: 'emlight',
          effectiveTheme: 'emlight',
          setTheme: () => {},
          toggleTheme: () => {},
        }}
      >
        <QueryClientProvider client={client}>
          <Panel />
        </QueryClientProvider>
      </ThemeContext.Provider>
    )
  );
  return container;
}

async function shot(el: HTMLElement, name: string): Promise<void> {
  for (const node of el.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/${name}.png`, element: el });
}

it("draws Discover's cards, each with its state and its one control", async () => {
  const el = await render();
  await vi.waitFor(() => expect(el.textContent).toContain('Notion'));
  expect(el.querySelector('[aria-label="Atlassian connected"]')).not.toBeNull();
  expect(el.querySelector('button[aria-label="Connect Notion"]')).not.toBeNull();
  expect(el.querySelector('button[aria-label="Turn on Sentry"]')).not.toBeNull();
  expect(el.textContent).toContain('Off in this workspace');
  expect(el.textContent).toContain('GitHub is not set up on this server.');
  expect(el.textContent).toContain('Coming soon');
  expect(el.textContent).toContain('Manage in Settings');
  expect(el.textContent).toContain('Request a connector');
  await shot(el, 'connectors');

  await act(async () =>
    [...el.querySelectorAll('button')].find((b) => b.textContent?.startsWith('Notion'))!.click()
  );
  expect(navigation.navigate).toHaveBeenCalledWith('connectors', {
    serverId: 'server',
    connector: 'notion',
  });
});

it("draws a connected service's profile: who, its facts and its agents", async () => {
  navigation.params = { serverId: 'server', connector: 'atlassian' };
  const el = await render();
  await vi.waitFor(() => expect(el.textContent).toContain('reviewer'));
  expect(el.textContent).toContain('Connected as ada@example.com · Read and write');
  expect(el.textContent).toContain('General');
  expect(el.textContent).toContain('Sign in at Atlassian');
  expect(el.textContent).toContain('1 hour');
  expect(el.textContent).toContain('Made by');
  for (const page of ['Documentation', 'Support', 'Privacy policy'])
    expect([...el.querySelectorAll('button')].some((b) => b.textContent === page)).toBe(true);
  expect(el.textContent).toContain('Disconnect');
  await shot(el, 'connector');
});
