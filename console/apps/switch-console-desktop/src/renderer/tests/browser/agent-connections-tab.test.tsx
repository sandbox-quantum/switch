/**
 * The drawer on an agent's Connectors tab for a service the server or the
 * workspace stops: it says why, as the service's card does, and offers no
 * control that the server would refuse. A grant there can still be removed.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import type { ServiceGrant } from '@shared/core/switch-servers/service-grants';

const workspaces = vi.hoisted(() => ({
  getServiceGrants: vi.fn(),
  getServiceConnections: vi.fn(),
  getGitHubConnection: vi.fn(),
  setServiceGrant: vi.fn(),
  removeServiceGrant: vi.fn(),
  updateAddressingPolicy: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { workspaces },
}));

import { AgentConnectionsTab } from '@renderer/features/managed-agents/agent-connections-tab';
import { modalStore } from '@renderer/lib/modal/modal-store';
import { appState } from '@renderer/lib/stores/app-state';

const GITHUB = {
  status: 'connected' as const,
  login: 'ada-gh',
  install_url: 'https://github.com/apps/example/installations/new',
  installations: [
    {
      id: 7,
      account: 'example-org',
      repositories: [{ id: 70, name: 'example-org/project' }],
    },
  ],
};

const SWITCHED_OFF =
  'GitHub is not enabled in this workspace. Ask a workspace admin; they switch it on under Connectors.';

function entry(slug: string, overrides: Partial<ConnectionCatalogEntry>): ConnectionCatalogEntry {
  return {
    slug,
    name: slug[0].toUpperCase() + slug.slice(1),
    category: 'Tools',
    description: `What ${slug} is.`,
    publisher: null,
    links: null,
    enabled: true,
    auth_type: 'oauth',
    connectable: true,
    status: 'connected',
    unavailable_reason: null,
    unavailable_code: null,
    sign_in_unavailable_reason: null,
    server_setup_needed: false,
    pass_through: true,
    grant_levels: false,
    levels_from_vendor: false,
    token_lifetime: 3600,
    agent_access_note: null,
    loopback_ports: null,
    key: null,
    external_identity: null,
    consent: null,
    connect_levels: [],
    replaced_by: [],
    access_limit: null,
    app: null,
    read_only_reason: null,
    sign_in_choices: null,
    paste: [],
    method: null,
    access_note: null,
    reconnect_code: null,
    reconnect_reason: null,
    choices: null,
    workspace_enabled: null,
    organization_locked: false,
    custom: null,
    ...overrides,
  };
}

const github = (overrides: Partial<ConnectionCatalogEntry>) =>
  entry('github', { name: 'GitHub', pass_through: false, ...overrides });

const GITHUB_GRANT: ServiceGrant = {
  service: 'github',
  name: 'GitHub',
  access: 'write',
  resources: { installation_id: 7, repository_ids: [70] },
  summary: 'helper can read and push to 1 repository, acting as the GitHub App.',
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  for (const mock of Object.values(workspaces)) mock.mockReset();
  workspaces.getGitHubConnection.mockResolvedValue(GITHUB);
  workspaces.setServiceGrant.mockResolvedValue(null);
  workspaces.removeServiceGrant.mockResolvedValue(null);
});

afterEach(async () => {
  sessionStorage.clear();
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(
  services: ConnectionCatalogEntry[],
  grants: ServiceGrant[]
): Promise<HTMLElement> {
  workspaces.getServiceConnections.mockResolvedValue(services);
  workspaces.getServiceGrants.mockResolvedValue({ grants, addressing_open: false });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <AgentConnectionsTab
          serverId="server"
          workspaceId="workspace"
          agentId="agent"
          agentName="helper"
          cloud={false}
        />
      </QueryClientProvider>
    )
  );
  return container;
}

function card(within: ParentNode, name: string): HTMLButtonElement | undefined {
  return [...within.querySelectorAll<HTMLButtonElement>('button[aria-expanded]')].find(
    (candidate) => candidate.textContent?.includes(name)
  );
}

function button(within: ParentNode, name: string): HTMLButtonElement | undefined {
  return [...within.querySelectorAll('button')].find(
    (candidate) => candidate.textContent?.trim() === name
  );
}

/** Opens the card's drawer and returns it. */
async function openDrawer(el: HTMLElement, name: string): Promise<HTMLElement> {
  await vi.waitFor(() => expect(card(el, name)).toBeDefined());
  await act(async () => card(el, name)!.click());
  const drawer = el.querySelector<HTMLElement>('[role="dialog"]');
  expect(drawer?.getAttribute('aria-label')).toBe(name);
  return drawer!;
}

it('offers to change a GitHub grant nothing stops', async () => {
  const el = await render([github({})], [GITHUB_GRANT]);
  const drawer = await openDrawer(el, 'GitHub');

  await vi.waitFor(() => expect(button(drawer, 'Change')).toBeDefined());
  await act(async () => button(drawer, 'Change')!.click());
  expect(drawer.textContent).toContain('Change which repositories helper reaches');
});

it('marks a GitHub grant short of its repositories, and offers to fix it', async () => {
  const short: ServiceGrant = {
    ...GITHUB_GRANT,
    resources: { installation_id: 7, repository_ids: [70, 72] },
    reach: {
      state: 'partial',
      checked_at: '2026-12-01T09:00:00Z',
      repositories: [
        { id: 70, name: 'example-org/project', state: 'ok', reason: null, fix_url: null },
        {
          id: 72,
          name: 'example-org/gone',
          state: 'missing',
          reason: 'not_in_installation',
          fix_url: null,
        },
      ],
    },
  };
  const el = await render([github({})], [short]);
  await vi.waitFor(() => expect(card(el, 'GitHub')!.textContent).toContain('Partial access'));
  const drawer = await openDrawer(el, 'GitHub');
  expect(drawer.textContent).toContain('It reaches 1 of its 2 repositories.');
  expect(drawer.textContent).not.toContain('web dashboard');
  expect(button(drawer, 'Fix access')).toBeDefined();
});

it('says on the grant what its agent goes without, who adds it and where', async () => {
  const withheld: ServiceGrant = {
    ...GITHUB_GRANT,
    withheld_permissions: [
      {
        permission: 'issues',
        level: 'write',
        given: null,
        missing_from: 'installation',
        account: 'example-org',
        url: 'https://github.com/organizations/example-org/settings/installations/7',
      },
    ],
  };
  const el = await render([github({})], [withheld]);
  const drawer = await openDrawer(el, 'GitHub');
  await vi.waitFor(() =>
    expect(drawer.textContent).toContain(
      "No Issues for now: example-org hasn't accepted it for the Switch GitHub App yet."
    )
  );
  const link = Array.from(drawer.querySelectorAll<HTMLAnchorElement>('a')).find(
    (anchor) => anchor.textContent === 'Review on GitHub'
  );
  expect(link?.href).toBe('https://github.com/organizations/example-org/settings/installations/7');
  // Not something to fix here: the card keeps its usual badge.
  expect(card(el, 'GitHub')!.textContent).not.toContain('Partial access');
});

it('says why a GitHub the workspace switched off does nothing, as its card does, and offers only Remove', async () => {
  const el = await render([github({ workspace_enabled: false })], [GITHUB_GRANT]);
  const drawer = await openDrawer(el, 'GitHub');
  expect(card(el, 'GitHub')!.textContent).toContain(SWITCHED_OFF);

  await vi.waitFor(() => expect(drawer.textContent).toContain('example-org/project'));
  expect(drawer.textContent).toContain(SWITCHED_OFF);
  expect(drawer.textContent).toContain(GITHUB_GRANT.summary);
  expect(button(drawer, 'Change')).toBeUndefined();
  expect(drawer.textContent).not.toContain('Change which repositories');
  expect(drawer.querySelector('input[aria-label="Add repository"]')).toBeNull();

  await act(async () => button(drawer, 'Remove')!.click());
  await vi.waitFor(() =>
    expect(workspaces.removeServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      service: 'github',
    })
  );
});

it('says why GitHub cannot be turned on here in place of its form', async () => {
  const reason =
    "GitHub can't be used here: it needs Switch to have an https address, or an http one on your own computer (localhost or 127.0.0.1).";
  const el = await render(
    [github({ unavailable_reason: reason, unavailable_code: 'needs_https' })],
    []
  );
  const drawer = await openDrawer(el, 'GitHub');
  expect(card(el, 'GitHub')!.textContent).toContain(reason);

  expect(drawer.textContent).toContain(reason);
  expect(drawer.textContent).not.toContain('Turn GitHub on for helper');
  expect(button(drawer, 'Turn on')).toBeUndefined();
  expect(drawer.querySelector('input[aria-label="Add repository"]')).toBeNull();
  expect(workspaces.setServiceGrant).not.toHaveBeenCalled();
});

it('says why a grant it has nothing to change on does nothing, and can remove it', async () => {
  const reason = 'Switched off here.';
  const el = await render(
    [entry('gitlab', { pass_through: false, unavailable_reason: reason })],
    [{ ...GITHUB_GRANT, service: 'gitlab', name: 'Gitlab', summary: 'helper can read Gitlab.' }]
  );
  const drawer = await openDrawer(el, 'Gitlab');

  expect(drawer.textContent).toContain(reason);
  expect(button(drawer, 'Change')).toBeUndefined();
  expect(button(drawer, 'Remove')).toBeDefined();
});

it('says once why an on/off service does nothing, and can still turn it off', async () => {
  const reason =
    'Example is not enabled in this workspace. Ask a workspace admin; they switch it on under Connectors.';
  const el = await render(
    [entry('example', { workspace_enabled: false })],
    [{ ...GITHUB_GRANT, service: 'example', name: 'Example', resources: {}, summary: 'On.' }]
  );
  const drawer = await openDrawer(el, 'Example');

  expect(drawer.textContent!.split(reason)).toHaveLength(2);
  await act(async () =>
    drawer.querySelector<HTMLElement>('[aria-label="Example for helper"]')!.click()
  );
  await vi.waitFor(() =>
    expect(workspaces.removeServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      service: 'example',
    })
  );
});

it('opens a not-connected service from its chip, and back on the tab opens its drawer once connected', async () => {
  const navigate = vi.spyOn(appState.navigation, 'navigate').mockImplementation(() => {});
  const linear = entry('linear', { status: 'not_connected' });
  const el = await render([github({}), linear], [GITHUB_GRANT]);
  await vi.waitFor(() => expect(el.querySelector('ul[aria-label="Not connected"]')).not.toBeNull());
  const chips = el.querySelector('ul[aria-label="Not connected"]')!;
  expect(el.textContent).toContain(
    'Not connected yet. Connect it in Connectors to turn it on here.'
  );
  await act(async () => button(chips, 'Linear')!.click());
  expect(navigate).toHaveBeenCalledWith('connectors', {
    serverId: 'server',
    connector: 'linear',
    back: { label: 'helper', view: appState.navigation.currentViewId },
  });
  navigate.mockRestore();

  await act(async () => root!.unmount());
  container!.remove();
  const back = await render([github({}), { ...linear, status: 'connected' }], [GITHUB_GRANT]);
  await vi.waitFor(() =>
    expect(back.querySelector('[role="dialog"]')?.getAttribute('aria-label')).toBe('Linear')
  );
  expect(back.querySelector('ul[aria-label="Not connected"]')).toBeNull();
});

it('says a connection made at Read holds the agent to Read, and opens its page to change it', async () => {
  const navigate = vi.spyOn(appState.navigation, 'navigate').mockImplementation(() => {});
  const setModal = vi.spyOn(modalStore, 'setModal').mockImplementation(() => {});
  const docs = entry('docs', { consent: 'read', connect_levels: ['read', 'write'] });
  const el = await render(
    [docs],
    [{ ...GITHUB_GRANT, service: 'docs', name: 'Docs', resources: {}, summary: 'On.' }]
  );
  const drawer = await openDrawer(el, 'Docs');

  expect(drawer.textContent).toContain('Your Docs connection allows only Read.');
  // Raising the connection reaches every agent with it on, so it is not offered from one agent's tab.
  expect(button(drawer, 'Reconnect with Read and write')).toBeUndefined();
  await act(async () => button(drawer, 'Change it on the Docs page')!.click());
  expect(setModal).not.toHaveBeenCalled();
  expect(navigate).toHaveBeenCalledWith('connectors', {
    serverId: 'server',
    connector: 'docs',
    back: { label: 'helper', view: appState.navigation.currentViewId },
  });
  navigate.mockRestore();
  setModal.mockRestore();
});

it('says nothing of the level where the connection already allows writing', async () => {
  const docs = entry('docs', { consent: 'write', connect_levels: ['read', 'write'] });
  const el = await render(
    [docs],
    [{ ...GITHUB_GRANT, service: 'docs', name: 'Docs', resources: {}, summary: 'On.' }]
  );
  const drawer = await openDrawer(el, 'Docs');
  expect(drawer.textContent).not.toContain('allows only Read');
});

it('says nothing of the level on a connection others replace', async () => {
  const docs = entry('docs', {
    consent: 'read',
    connect_levels: ['read', 'write'],
    replaced_by: ['docs-2'],
  });
  const el = await render(
    [docs],
    [{ ...GITHUB_GRANT, service: 'docs', name: 'Docs', resources: {}, summary: 'On.' }]
  );
  const drawer = await openDrawer(el, 'Docs');
  expect(drawer.textContent).not.toContain('allows only Read');
});
