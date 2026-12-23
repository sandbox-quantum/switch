import { ownerOnlyPolicy } from '@switch-console/chat-ui/model/owner-policy';
/**
 * An agent's Service access, in its settings: the grants with the repositories
 * they reach, a grant a cloud agent works without, the warning when anyone can
 * address the agent, and the GitHub grant form. Shown to the agent's owner
 * only: anyone else's read of the grants is refused, and the section is not
 * drawn at all.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import type { ServiceGrants } from '@shared/core/switch-servers/service-grants';

const agents = vi.hoisted(() => ({ getAgents: vi.fn() }));
const workspaces = vi.hoisted(() => ({
  getServiceGrants: vi.fn(),
  getServiceConnections: vi.fn(),
  getGitHubConnection: vi.fn(),
  setServiceGrant: vi.fn(),
  removeServiceGrant: vi.fn(),
  updateAddressingPolicy: vi.fn(),
}));

const navigation = vi.hoisted(() => ({ navigate: vi.fn() }));
const serverFlags = vi.hoisted(() => ({ service_connections: true }));
const featureFlags = vi.hoisted(() => ({
  get: vi.fn(async () => ({ success: true, data: { flags: { ...serverFlags } } })),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { agents, workspaces, featureFlags },
}));

vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: navigation.navigate }),
  useCurrentViewId: () => 'locations',
}));

import {
  ServiceGrantsRow,
  ServiceGrantsSettingsSection,
} from '@renderer/features/locations/components/settings-view/sections/service-grants-settings-section';

const GITHUB = {
  status: 'connected' as const,
  login: 'ada-gh',
  install_url: 'https://github.com/apps/example/installations/new',
  installations: [
    {
      id: 7,
      account: 'example-org',
      repositories: [
        { id: 70, name: 'example-org/project' },
        { id: 71, name: 'example-org/docs' },
      ],
    },
  ],
};

const GRANTED: ServiceGrants = {
  grants: [
    {
      service: 'github',
      name: 'GitHub',
      access: 'write',
      resources: { installation_id: 7, repository_ids: [70] },
      summary: 'helper can read and push to 1 repository, acting as the GitHub App.',
    },
  ],
  addressing_open: true,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  for (const mock of [agents.getAgents, navigation.navigate, ...Object.values(workspaces)])
    mock.mockReset();
  serverFlags.service_connections = true;
  agents.getAgents.mockResolvedValue([
    {
      id: 'local-agent',
      name: 'helper',
      workspaceId: 'workspace',
      serverId: 'server',
      switchAgentId: 'agent',
    },
  ]);
  workspaces.getGitHubConnection.mockResolvedValue(GITHUB);
  workspaces.getServiceConnections.mockResolvedValue([]);
  workspaces.setServiceGrant.mockResolvedValue(null);
  workspaces.removeServiceGrant.mockResolvedValue(null);
  workspaces.updateAddressingPolicy.mockResolvedValue(undefined);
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
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <ServiceGrantsSettingsSection locationId="location" agentId="local-agent" />
      </QueryClientProvider>
    )
  );
  return container;
}

function button(within: ParentNode, name: string): HTMLButtonElement | undefined {
  return [...within.querySelectorAll('button')].find(
    (candidate) => candidate.textContent?.trim() === name
  );
}

it('shows each grant with its repositories and what a GitHub grant means', async () => {
  workspaces.getServiceGrants.mockResolvedValue(GRANTED);
  const el = await render();

  await vi.waitFor(() => expect(el.textContent).toContain(GRANTED.grants[0]!.summary));
  await vi.waitFor(() => expect(el.textContent).toContain('example-org/project'));
  expect(el.textContent).toContain('show as the Switch GitHub App');
  expect(el.textContent).toContain('Not available on Windows yet');
  expect(workspaces.getServiceGrants).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    agentId: 'agent',
  });
});

it('makes the agent owner-only from the warning', async () => {
  workspaces.getServiceGrants.mockResolvedValue(GRANTED);
  const el = await render();

  await vi.waitFor(() => expect(button(el, 'Make owner-only')).toBeDefined());
  await act(async () => button(el, 'Make owner-only')!.click());
  await vi.waitFor(() =>
    expect(workspaces.updateAddressingPolicy).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      policy: ownerOnlyPolicy(),
    })
  );
});

it('says what removing a grant does, and does not, on your computer', async () => {
  workspaces.getServiceGrants.mockResolvedValue(GRANTED);
  const el = await render();

  await vi.waitFor(() => expect(button(el, 'Remove')).toBeDefined());
  expect(button(el, 'Remove')!.title).toContain('may still use your own sign-in');
  await act(async () => button(el, 'Remove')!.click());
  await vi.waitFor(() =>
    expect(el.textContent).toContain('Removing it stops Switch giving this access.')
  );
  expect(workspaces.removeServiceGrant).toHaveBeenCalledWith({
    workspaceId: 'workspace',
    agentId: 'agent',
    service: 'github',
  });
});

it('grants GitHub on the repositories picked, for reading unless asked', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [],
    addressing_open: false,
  });
  const el = await render();

  // One account: nothing to choose there. Nothing is chosen until a repository is.
  const docs = () =>
    [...el.querySelectorAll('label')].find((label) =>
      label.textContent?.includes('example-org/docs')
    );
  await vi.waitFor(() => expect(docs()).toBeDefined());
  expect(el.querySelector('[aria-label="GitHub account"]')).toBeNull();
  expect(el.textContent).toContain('Turn GitHub on for helper');
  expect(button(el, 'Turn on')?.disabled).toBe(true);
  await act(async () => docs()!.querySelector<HTMLElement>('[role="checkbox"]')!.click());
  expect(button(el, 'Turn on')?.disabled).toBe(false);
  await act(async () => button(el, 'Turn on')!.click());

  await vi.waitFor(() =>
    expect(workspaces.setServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      service: 'github',
      access: 'read',
      resources: { installation_id: 7, repository_ids: [71] },
    })
  );
});

it("offers GitHub for reading only where the server's App can't write, saying why", async () => {
  const reason =
    "Switch's GitHub App lets agents read only, so GitHub can't be granted for writing.";
  workspaces.getServiceGrants.mockResolvedValue({ grants: [], addressing_open: false });
  workspaces.getServiceConnections.mockResolvedValue([
    onOff('connected', {
      slug: 'github',
      name: 'GitHub',
      pass_through: false,
      grant_levels: false,
      levels_from_vendor: false,
      read_only_reason: reason,
    }),
  ]);
  const el = await render();

  const push = () => el.querySelector<HTMLButtonElement>('[aria-label="Read and push"]');
  await vi.waitFor(() => expect(el.textContent).toContain(reason));
  expect(push()?.disabled).toBe(true);
  expect(el.querySelector<HTMLButtonElement>('[aria-label="Read"]')?.disabled).toBe(false);
});

it('draws nothing for someone who does not own the agent', async () => {
  workspaces.getServiceGrants.mockResolvedValue(null);
  const el = await render();

  await vi.waitFor(() => expect(workspaces.getServiceGrants).toHaveBeenCalled());
  await act(async () => {});
  expect(el.textContent).toBe('');
});

it('draws nothing, and asks nothing, where the server has service connections off', async () => {
  serverFlags.service_connections = false;
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [],
    addressing_open: false,
  });
  const el = await render();

  await vi.waitFor(() => expect(featureFlags.get).toHaveBeenCalledWith('server'));
  await act(async () => {});
  expect(el.textContent).toBe('');
  expect(workspaces.getServiceGrants).not.toHaveBeenCalled();
});

it('changes which repositories a GitHub grant reaches, in a form that never says "grant"', async () => {
  workspaces.getServiceGrants.mockResolvedValue(GRANTED);
  const el = await render();

  await vi.waitFor(() => expect(button(el, 'Change')).toBeDefined());
  await act(async () => button(el, 'Change')!.click());
  await vi.waitFor(() =>
    expect(el.textContent).toContain('Change which repositories helper reaches')
  );
  const form = button(el, 'Save')!.closest('.rounded-lg')!;
  expect(form.textContent).toContain('Change which repositories helper reaches');
  expect(form.textContent).not.toMatch(/\bgrant/i);
});

it('says so when the grants could not be loaded', async () => {
  workspaces.getServiceGrants.mockRejectedValue(new Error('Switch gateway returned 500'));
  const el = await render();

  await vi.waitFor(() => expect(el.textContent).toContain('Switch gateway returned 500'));
});

it("reads the GitHub connection of the agent's own workspace", async () => {
  workspaces.getServiceGrants.mockResolvedValue(GRANTED);
  await render();

  await vi.waitFor(() => expect(workspaces.getGitHubConnection).toHaveBeenCalledWith('workspace'));
});

it("says only what applies to a cloud agent's GitHub grant", async () => {
  workspaces.getServiceGrants.mockResolvedValue(GRANTED);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <ServiceGrantsRow
          serverId="server"
          workspaceId="workspace"
          agentId="agent"
          agentName="reviewer"
          cloud
        />
      </QueryClientProvider>
    )
  );

  await vi.waitFor(() => expect(container!.textContent).toContain(GRANTED.grants[0]!.summary));
  expect(container!.textContent).toContain('show as the Switch GitHub App');
  expect(container!.textContent).not.toContain('Not available on Windows yet');
  expect(container!.textContent).not.toContain('On your computer');
});

function onOff(
  status: ConnectionCatalogEntry['status'],
  overrides: Partial<ConnectionCatalogEntry> = {}
): ConnectionCatalogEntry {
  return {
    slug: 'example',
    name: 'Example',
    category: 'Project management',
    description: 'Example work items.',
    publisher: null,
    links: null,
    enabled: true,
    auth_type: 'oauth',
    connectable: true,
    status,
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
    workspace_enabled: null,
    organization_locked: false,
    custom: null,
    ...overrides,
  };
}

function exampleSwitch(el: HTMLElement): HTMLElement | null {
  return el.querySelector<HTMLElement>('[aria-label="Example for helper"]');
}

it('turns a connected on/off service on with no level to choose', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([onOff('connected')]);
  const el = await render();

  await vi.waitFor(() => expect(exampleSwitch(el)).not.toBeNull());
  expect(el.textContent).toContain('Off');
  expect(el.textContent).toContain('When enabled, helper accesses Example on your behalf');
  expect(el.textContent).toContain('within one minute');
  expect(el.textContent).not.toContain('stays valid at Example');
  await act(async () => exampleSwitch(el)!.click());
  await vi.waitFor(() =>
    expect(workspaces.setServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      service: 'example',
      access: null,
      resources: {},
    })
  );
  expect(workspaces.getServiceConnections).toHaveBeenCalledWith('workspace');
});

it('turns an on/off grant off, and says a longer-lived token outlasts it', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [
      {
        service: 'example',
        name: 'Example',
        access: 'write',
        resources: {},
        summary: 'helper reads and writes Example as you.',
      },
    ],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([
    onOff('connected', { token_lifetime: 24 * 3600 }),
  ]);
  const el = await render();

  await vi.waitFor(() =>
    expect(el.textContent).toContain('helper reads and writes Example as you.')
  );
  expect(el.textContent).toContain(
    'may keep working at Example until it expires, up to 24 hours after it was handed out'
  );
  // Its grant is the switch, not a card with Change and Remove.
  expect(button(el, 'Remove')).toBeUndefined();
  await act(async () => exampleSwitch(el)!.click());
  await vi.waitFor(() =>
    expect(workspaces.removeServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      service: 'example',
    })
  );
});

it('shows the level of a service that lists its tools, and changes it', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [
      {
        service: 'example',
        name: 'Example',
        access: 'read',
        resources: {},
        summary: 'helper can read Example.',
      },
    ],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([onOff('connected', { grant_levels: true })]);
  const el = await render();

  await vi.waitFor(() => expect(el.textContent).toContain('helper can read Example.'));
  expect(el.textContent).toContain('With Read it is offered only the tools that look things up');
  const level = el.querySelector('[aria-label="Example level for helper"]');
  expect(level).not.toBeNull();
  await act(async () => button(level!, 'Read and write')!.click());
  await vi.waitFor(() =>
    expect(workspaces.setServiceGrant).toHaveBeenCalledWith({
      workspaceId: 'workspace',
      agentId: 'agent',
      service: 'example',
      access: 'write',
      resources: {},
    })
  );
});

it('offers no level for an on/off service that does not list its tools', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [
      {
        service: 'example',
        name: 'Example',
        access: 'write',
        resources: {},
        summary: 'helper reads and writes Example as you.',
      },
    ],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([onOff('connected')]);
  const el = await render();

  await vi.waitFor(() => expect(exampleSwitch(el)).not.toBeNull());
  expect(el.querySelector('[aria-label="Example level for helper"]')).toBeNull();
});

it('cannot turn on a service that is not connected, or not available, and says why', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([
    onOff('not_connected'),
    onOff('connected', {
      slug: 'other',
      name: 'Other',
      unavailable_reason: 'Switched off on this server.',
    }),
  ]);
  const el = await render();

  await vi.waitFor(() => expect(exampleSwitch(el)).not.toBeNull());
  expect(exampleSwitch(el)!.getAttribute('aria-disabled') ?? '').not.toBe('false');
  expect(el.textContent).toContain('first connect it from Connectors');
  expect(el.textContent).toContain('Switched off on this server.');
  await act(async () => exampleSwitch(el)!.click());
  await act(async () => el.querySelector<HTMLElement>('[aria-label="Other for helper"]')!.click());
  expect(workspaces.setServiceGrant).not.toHaveBeenCalled();
});

it('says a key service is used with the owner’s key, and nothing of tokens expiring', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([
    onOff('connected', {
      auth_type: 'api_key',
      token_lifetime: 24 * 3600,
      key: {
        fields: [{ name: 'api_key', label: 'API key', secret: true, help: null, choices: null }],
        help_url: null,
      },
    }),
  ]);
  const el = await render();

  await vi.waitFor(() => expect(exampleSwitch(el)).not.toBeNull());
  expect(el.textContent).toContain(
    "When enabled, helper accesses Example using your key, within the key's permissions. Disabling access takes effect within one minute."
  );
  expect(el.textContent).not.toContain('token');
  expect(el.textContent).not.toContain('expires');
});

it('shows a Reconnect button for an on/off service whose sign-in expired or fails with connector_revoked', async () => {
  workspaces.getServiceGrants.mockResolvedValue({
    grants: [],
    addressing_open: false,
  });
  workspaces.getServiceConnections.mockResolvedValue([onOff('connected')]);
  workspaces.setServiceGrant.mockRejectedValue(
    Object.assign(new Error('Reconnect Example in Switch Console, under Connectors, first.'), {
      code: 'connector_revoked',
    })
  );
  const el = await render();

  await vi.waitFor(() => expect(exampleSwitch(el)).not.toBeNull());
  await act(async () => exampleSwitch(el)!.click());
  await vi.waitFor(() => expect(button(el, 'Reconnect Example')).toBeDefined());
  expect(el.textContent).toContain('Your Example sign-in expired.');
  expect(el.textContent).not.toContain('Could not change its access.');
  await act(async () => button(el, 'Reconnect Example')!.click());
  expect(navigation.navigate).toHaveBeenCalledWith('connectors', {
    serverId: 'server',
    connector: 'example',
    back: { label: 'helper', view: 'locations' },
  });
});
