import type { CloudVersion } from '@switch-console/chat-ui/model/cloud-update';
/**
 * Settings → Devices and a device's page, as Console draws them from the
 * shared devices list and device page: one card per device opening its page,
 * the removed ones folded away, and the page's notices, cards, agents and
 * actions. Each case saves a screenshot under the app's gitignored
 * `build/acceptance/devices/`.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import type { MachineDetail, ManagedAgentView } from '@shared/core/managed-agents/managed-agents';

const navigate = vi.hoisted(() => vi.fn());
const showModal = vi.hoisted(() => vi.fn());
const fixtures = vi.hoisted(() => ({
  machines: [] as unknown[],
  agents: [] as unknown[],
  clouds: [] as unknown[],
}));
const updateCloudMachine = vi.hoisted(() => vi.fn());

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
    featureFlags: { get: async () => ({ success: true, data: { flags: {} } }) },
    userChanges: { watch: async () => false, unwatch: async () => {} },
    switchServers: { updateCloudMachine },
  },
}));
vi.mock('@renderer/features/machines/use-machines', () => ({
  useMachineDetails: () => ({ data: fixtures.machines, error: null }),
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  MANAGED_AGENTS_KEY: 'managed-agents',
  useManagedAgents: () => ({ data: fixtures.agents, isError: false }),
}));
vi.mock('@renderer/features/cloud-agents/use-cloud-agents', () => ({
  CLOUD_MACHINES_KEY: 'cloud-machines',
  useCloudMachines: () => ({ data: fixtures.clouds, error: null }),
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ hosted_agents: true }),
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { activeServerId: 'server', idOnServerInScope: () => 'workspace' },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    servers: [
      {
        id: 'server',
        name: 'Acme',
        url: 'https://switch.example.com',
        managed: false,
        managementKind: null,
        sshHost: null,
      },
    ],
    statusFor: () => ({ user: { name: 'Ada Lovelace' } }),
    isConnected: () => true,
  },
}));
vi.mock('@renderer/lib/layout/navigation-provider', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useNavigate: () => ({ navigate }),
  useParams: () => ({
    params: { serverId: 'server', machineId: 'standalone', name: 'build-box' },
  }),
}));
vi.mock('@renderer/lib/modal/modal-provider', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useShowModal: (id: string) => (args: unknown) => showModal(id, args),
}));
vi.mock('@renderer/lib/components/agent-avatar', () => ({
  AgentAvatar: ({ name, size }: { name: string; size: number }) => (
    <span style={{ width: size, height: size }} className="inline-block rounded-full bg-border">
      {name.slice(0, 1)}
    </span>
  ),
}));

import '@renderer/index.css';
import { DevicesSettingsPage } from '@renderer/features/machines/devices-settings-page';
import { machineView } from '@renderer/features/machines/machine-view';
import { ThemeContext } from '@renderer/lib/providers/theme-provider';

const SHOTS = '../../../../build/acceptance/devices';

function machine(patch: Partial<MachineDetail> & { id: string; name: string }): MachineDetail {
  return {
    kind: 'daemon',
    state: 'online',
    providers: [],
    acceptsLogins: true,
    browserSignIn: false,
    cloud: false,
    workspacesDir: '/home/ada/switch-workspaces',
    os: 'linux',
    local: null,
    description: null,
    platform: { os: 'linux', arch: 'x86_64', osVersion: '6.8' },
    version: '1.9.7',
    connection: {
      connectedAt: '2026-11-30T08:00:00Z',
      disconnectedAt: null,
      disconnectReason: null,
    },
    release: { wanted: '1.9.7', running: '1.9.7', current: true },
    releaseWithheld: null,
    updatedBy: 'self',
    update: null,
    resources: {
      diskFreeBytes: 120 * 1024 ** 3,
      diskTotalBytes: 500 * 1024 ** 3,
      memFreeBytes: 9 * 1024 ** 3,
      memTotalBytes: 32 * 1024 ** 3,
      sessionsRunning: 1,
      sessionsMax: 4,
    },
    agents: [],
    lastSeenAt: '2026-11-30T09:00:00Z',
    observedAt: '2026-11-30T09:00:00Z',
    createdAt: '2026-10-01T10:00:00Z',
    revokedAt: null,
    ...patch,
  };
}

function agent(agentId: string, name: string, machineId: string): ManagedAgentView {
  return {
    serverId: 'server',
    workspaceId: 'workspace',
    agentId,
    name,
    displayName: null,
    iconUrl: null,
    description: '',
    machine: { id: machineId, name: 'build-box', kind: 'daemon', state: 'online' },
    desiredState: 'running',
    revision: 1,
    definition: {
      provider: 'claude',
      model: null,
      advancedConfig: {},
      instructions: '',
      autoMode: false,
      autoApprove: false,
      directory: `/home/ada/switch-workspaces/${name}`,
      isolation: 'shared',
    },
    status: {
      process: 'running',
      attached: true,
      reason: null,
      detail: null,
      directory: `/home/ada/switch-workspaces/${name}`,
    },
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(async () => {
  await page.viewport(1100, 1700);
  navigate.mockReset();
  showModal.mockReset();
  fixtures.machines = [
    machine({
      id: 'standalone',
      name: 'build-box',
      description: 'The CI runner',
      providers: [
        {
          provider: 'claude',
          ready: false,
          problem: 'login expired',
          detail: null,
          loginHelps: true,
          version: '2.1.0',
          authSource: 'sealed',
          checkedAt: '2026-11-30T08:30:00Z',
        },
      ],
      release: { wanted: '1.9.8', running: '1.9.7', current: false },
      agents: [
        {
          agentId: 'reviewer',
          process: 'running',
          attached: true,
          activeSessions: 1,
          restarts10m: 0,
          since: null,
          reason: null,
          detail: null,
        },
      ],
    }),
    machine({
      id: 'laptop',
      name: 'ada-mbp',
      kind: 'console',
      local: { kind: 'this-computer' },
      acceptsLogins: false,
    }),
    machine({ id: 'cloud', name: 'Switch Cloud', kind: 'ec2', cloud: true, state: 'offline' }),
    machine({ id: 'old', name: 'old-box', state: 'revoked', revokedAt: '2026-11-01T10:00:00Z' }),
  ];
  fixtures.agents = [
    agent('reviewer', 'reviewer', 'standalone'),
    agent('writer', 'writer', 'standalone'),
  ];
  fixtures.clouds = [];
  updateCloudMachine.mockReset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(node: React.ReactNode): Promise<HTMLDivElement> {
  container = document.createElement('div');
  container.style.width = '960px';
  container.style.padding = '24px';
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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
        <QueryClientProvider client={client}>{node}</QueryClientProvider>
      </ThemeContext.Provider>
    )
  );
  return container;
}

async function shot(el: HTMLElement, name: string): Promise<void> {
  for (const node of el.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/${name}.png`, element: el });
}

function button(el: HTMLElement, label: string): HTMLElement | undefined {
  return [...el.querySelectorAll<HTMLElement>('button, [role="button"]')].find((b) =>
    b.textContent?.includes(label)
  );
}

it('lists each live device on a card that opens its page, the removed one folded away', async () => {
  const el = await render(<DevicesSettingsPage />);
  expect(el.textContent).toContain('Devices that host your agents on Switch Rooms.');
  expect(el.textContent).toContain('ada-mbp (this computer)');
  expect(el.textContent).toContain('2 agents');
  expect(el.textContent).toContain('Behind');
  expect(el.textContent).not.toContain('old-box');
  expect(el.textContent).toContain('Removed');
  expect(button(el, 'Switch Cloud')).toBeDefined();
  await shot(el, 'devices-list');

  await act(async () => button(el, 'build-box')!.click());
  expect(navigate).toHaveBeenCalledWith('machine', {
    serverId: 'server',
    machineId: 'standalone',
    name: 'build-box',
  });
});

it("draws a device's page: notices, details, its agents and what can be done to it", async () => {
  const Panel = machineView.MainPanel;
  const el = await render(<Panel />);
  expect(el.textContent).toContain('build-box');
  expect(el.textContent).toContain('Ada Lovelace · The CI runner');
  expect(el.textContent).toContain('Standalone machine');
  // A device that updates itself says it is behind on its Controller updates card.
  expect(el.textContent).toContain('Controller updatesBehind');
  expect(el.textContent).toContain('Server release1.9.8');
  expect(el.textContent).toContain('A provider cannot run agents');
  expect(el.textContent).toContain('Console sign-ins');
  expect(el.textContent).toContain('Agents · 2');
  expect(el.textContent).toContain('…/reviewer');
  expect(el.textContent).toContain('120.0 GB free of 500.0 GB');
  expect(el.textContent).toContain('AI providers');
  expect(button(el, 'Restart controller')).toBeUndefined();
  await shot(el, 'device-page');

  await act(async () => button(el, 'New agent')!.click());
  expect(showModal).toHaveBeenCalledWith('addAgentModal', {
    entryPoint: 'machine_page',
    machine: { serverId: 'server', machineId: 'standalone' },
  });
  await act(async () => button(el, 'reviewer')!.click());
  expect(navigate).toHaveBeenCalledWith('managedAgent', {
    serverId: 'server',
    agentId: 'reviewer',
    name: 'reviewer',
  });
  await act(async () => button(el, 'Move…')!.click());
  expect(showModal).toHaveBeenCalledWith('agentPlacementModal', {
    agent: expect.objectContaining({ agentId: 'reviewer' }),
  });
});

function cloudVersion(patch: Partial<CloudVersion> = {}): CloudVersion {
  return {
    current: '0.3.0',
    target: '0.4.0',
    up_to_date: false,
    on_hold: false,
    update_available: true,
    can_update: true,
    busy_agents: 0,
    update: null,
    ...patch,
  };
}

function updating(
  state: NonNullable<CloudVersion['update']>['state'],
  patch: Partial<NonNullable<CloudVersion['update']>> = {},
  version: Partial<CloudVersion> = {}
): CloudVersion {
  return cloudVersion({
    update: {
      mode: 'when_idle',
      state,
      started_at: '2026-12-15T10:00:00Z',
      wait_until: null,
      error: null,
      downgraded: false,
      was_asleep: false,
      ...patch,
    },
    ...version,
  });
}

function cloudMachine(version: CloudVersion | undefined, sleeping: boolean): CloudMachine {
  return {
    machine_id: 'm1',
    state: sleeping ? 'stopped' : 'ready',
    desired_state: sleeping ? 'stopped' : 'running',
    stop_reason: sleeping ? 'idle' : null,
    stopped_by_admin: false,
    sleeping,
    revision: 3,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: '2026-12-15T10:00:00Z',
    disk: null,
    memory: null,
    agents: [],
    controller_id: 'cloud',
    ...(version ? { version } : {}),
  };
}

/** Settings → Devices with the cloud device in one state, its card returned. */
async function cloudCard(
  version: CloudVersion | undefined,
  { sleeping = false }: { sleeping?: boolean } = {}
): Promise<HTMLElement> {
  fixtures.machines = [
    machine({
      id: 'cloud',
      name: 'Switch Cloud',
      kind: 'ec2',
      cloud: true,
      state: sleeping ? 'offline' : 'online',
      release: { wanted: '1.9.8', running: '1.9.7', current: false },
    }),
  ];
  fixtures.clouds = [cloudMachine(version, sleeping)];
  const el = await render(<DevicesSettingsPage />);
  return [...el.querySelectorAll<HTMLElement>('div[role="button"]')].find((card) =>
    card.textContent?.includes('Switch Cloud')
  )!;
}

const upToDate = { current: '0.4.0', target: null, up_to_date: true, update_available: false };

it.each([
  ['up-to-date', cloudVersion(upToDate), false, 'Version: 0.4.0 · Up to date'],
  ['update-available', cloudVersion(), false, 'Version: 0.3.0 · Update available (0.4.0)'],
  ['no-name-latest', cloudVersion({ ...upToDate, current: null }), false, 'Version: Latest'],
  [
    'no-name-update-available',
    cloudVersion({ current: null }),
    false,
    'Version: Update available (0.4.0)',
  ],
  [
    'no-target-name',
    cloudVersion({ current: null, target: null }),
    false,
    'Version: Update available',
  ],
  [
    'on-hold',
    cloudVersion({ on_hold: true, update_available: false, can_update: false }),
    false,
    'Version: 0.3.0 · An update is on hold',
  ],
  [
    'admin-no-button',
    cloudVersion({ can_update: false }),
    false,
    'Version: 0.3.0 · Update available (0.4.0)',
  ],
  [
    'waiting',
    updating('waiting', {}, { busy_agents: 2 }),
    false,
    'Waiting for 2 agents to finish replying',
  ],
  [
    'race',
    updating('waiting', { downgraded: true }, { busy_agents: 1 }),
    false,
    "An agent started replying, so it will update when it's done.",
  ],
  ['still-busy', updating('still_busy', {}, { busy_agents: 1 }), false, 'Agents are still busy'],
  ['restarting', updating('restarting'), false, 'Restarting, a few minutes'],
  ['starting', updating('starting'), false, 'Starting on 0.4.0'],
  ['done', updating('done', {}, upToDate), false, 'Version: 0.4.0 · Up to date'],
  [
    'failed',
    updating('failed', { error: 'start_failed' }),
    false,
    'Your cloud device is back on 0.3.0 and your agents are running.',
  ],
  [
    'failed-rollback',
    updating('failed', { error: 'rollback_failed' }),
    false,
    "We've been alerted and are looking at it.",
  ],
  [
    'ended-after-2-hours',
    updating('failed', { error: 'stayed_busy' }),
    false,
    "Your agents stayed busy, so it didn't update.",
  ],
  [
    'newer-being-tested',
    updating(
      'failed',
      { error: 'newer_testing' },
      { target: '0.5.0', update_available: false, can_update: false }
    ),
    false,
    'A newer version is being tested.',
  ],
  ['asleep', cloudVersion(), true, 'Version: 0.3.0 · Update available (0.4.0)'],
  [
    'asleep-ready',
    updating('ready_on_wake', { was_asleep: true }, { update_available: false, can_update: false }),
    true,
    'Ready: it wakes on 0.4.0 next time.',
  ],
] as const)('shows the cloud device %s on its card', async (name, version, sleeping, text) => {
  const card = await cloudCard(version, { sleeping });
  expect(card.textContent).toContain(text);
  expect(card.textContent).not.toMatch(/older version|Latest.*Up to date|Update to /);
  // With no name for the version, the line is how it stands alone (beside Update now).
  if (name.startsWith('no-'))
    expect(
      card.querySelector('[data-testid="cloud-update"]')?.textContent?.replace('Update now', '')
    ).toBe(text);
  // The card's version says it: no controller Behind beside it.
  expect(card.textContent).not.toContain('Behind');
  if (name === 'admin-no-button') expect(button(card, 'Update now')).toBeUndefined();
  expect(card.textContent).toContain('Cloud device · ');
  await shot(card, `cloud-update-${name}`);
});

it('shows the cloud device as before where its server says nothing of versions', async () => {
  const card = await cloudCard(undefined);
  expect(card.textContent).toContain('Behind');
  expect(card.querySelector('[data-testid="cloud-update"]')).toBeNull();
});

it('asks before updating the cloud device, and does not open its page', async () => {
  updateCloudMachine.mockResolvedValue({
    kind: 'started',
    version: updating('restarting'),
    downgraded: false,
  });
  const card = await cloudCard(cloudVersion());
  await act(async () => button(card, 'Update now')!.click());
  expect(navigate).not.toHaveBeenCalled();
  const dialog = document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
  expect(dialog.textContent).toContain('Update your cloud device to 0.4.0?');
  expect(dialog.textContent).not.toContain('interrupted');
  await shot(dialog, 'cloud-update-confirm-idle');

  await act(async () => button(dialog, 'Update now')!.click());
  expect(updateCloudMachine).toHaveBeenCalledWith('server', 'm1', {
    mode: 'now',
    seen_busy: false,
    target: '0.4.0',
  });
  expect(navigate).not.toHaveBeenCalled();
});

it('with agents busy, offers to wait for them or stop them', async () => {
  updateCloudMachine.mockResolvedValue({
    kind: 'started',
    version: updating('waiting'),
    downgraded: false,
  });
  const card = await cloudCard(cloudVersion({ busy_agents: 2 }));
  await act(async () => button(card, 'Update now')!.click());
  const dialog = document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
  expect(dialog.textContent).toContain('2 agents are replying right now.');
  expect(dialog.textContent).toContain(
    'Their replies stop and your cloud device restarts, which takes a few minutes. Stopped replies are marked as interrupted in chat.'
  );
  // The safe choice has the focus.
  await expect.poll(() => document.activeElement?.textContent).toBe('Update when agents finish');
  await shot(dialog, 'cloud-update-confirm-busy');

  // Escape cancels, sending nothing; opened again, the safe choice has the focus again.
  await act(async () => {
    document.activeElement!.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })
    );
  });
  await expect.poll(() => document.querySelector('[data-slot="dialog-content"]')).toBeNull();
  expect(updateCloudMachine).not.toHaveBeenCalled();
  await act(async () => button(card, 'Update now')!.click());
  const again = document.querySelector<HTMLElement>('[data-slot="dialog-content"]')!;
  await expect.poll(() => document.activeElement?.textContent).toBe('Update when agents finish');

  await act(async () => button(again, 'Update when agents finish')!.click());
  expect(updateCloudMachine).toHaveBeenCalledWith('server', 'm1', {
    mode: 'when_idle',
    seen_busy: true,
    target: '0.4.0',
  });
});
