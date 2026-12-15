/**
 * Changing a managed agent's AI provider, and moving it to a device that
 * lacks its provider, as Console draws them: the agent settings' provider
 * row beside its device, the profile's actions, the Change AI provider
 * dialog, and the Move dialog switching provider with the move or waking a
 * sleeping Switch Cloud box. Each case saves a screenshot under the app's
 * gitignored `build/acceptance/provider-change/`.
 */
import { AgentProfileActions } from '@switch-console/chat-ui/components/agent-profile-actions';
import {
  type ChangeProviderOption,
  ChangeProviderModal,
} from '@switch-console/chat-ui/components/change-provider-modal';
import {
  type MoveAgentMachine,
  MoveAgentModal,
} from '@switch-console/chat-ui/components/move-agent-modal';
import { moveTargetOn, providerReadiness } from '@switch-console/chat-ui/model/provider-placement';
import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';
import type { ManagedAgentView, OwnedMachine } from '@shared/core/managed-agents/managed-agents';

const managedAgents = vi.hoisted(() => ({
  machines: vi.fn(),
  update: vi.fn(),
  advancedConfigSchema: vi.fn(),
}));
const workspaces = vi.hoisted(() => ({
  updateAgentDisplayName: vi.fn(),
  updateAgentDescription: vi.fn(),
  updateAgentIcon: vi.fn(),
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
    managedAgents,
    workspaces,
    agents: { modelCatalogue: async () => ({ kind: 'available', models: [] }) },
    userChanges: { watch: async () => false, unwatch: async () => {} },
  },
}));
vi.mock(
  '@renderer/features/locations/components/settings-view/sections/addressing-policy-settings-section',
  () => ({ AddressingPolicyRow: () => null })
);
vi.mock(
  '@renderer/features/locations/components/settings-view/sections/can-manage-agents-settings-section',
  () => ({ CanManageAgentsRow: () => null })
);
vi.mock(
  '@renderer/features/locations/components/settings-view/sections/service-grants-settings-section',
  () => ({ ServiceGrantsRow: () => null })
);
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ agent_chats: false, service_connections: false }),
}));
vi.mock('@renderer/lib/components/agent-icon-picker', () => ({ AgentIconPicker: () => null }));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: () => () => {},
}));

import '@renderer/index.css';
import { ManagedAgentPage } from '@renderer/features/managed-agents/managed-agent-page';

const SHOTS = '../../../../build/acceptance/provider-change/new';

const AGENT: ManagedAgentView = {
  serverId: 'server-1',
  workspaceId: 'workspace-1',
  agentId: 'agent-1',
  name: 'pm-agent',
  displayName: null,
  iconUrl: null,
  description: 'Writes PRDs',
  machine: { id: 'controller-1', name: 'laptop', kind: 'console', state: 'online' },
  desiredState: 'running',
  revision: 1,
  definition: {
    provider: 'claude',
    model: null,
    advancedConfig: {},
    instructions: 'Be brief.',
    autoApprove: false,
    autoMode: true,
    directory: '/work/pm',
    isolation: 'shared',
  },
  status: { process: 'running', attached: true, reason: null, detail: null, directory: null },
};

const LAPTOP: OwnedMachine = {
  ...AGENT.machine!,
  local: { kind: 'this-computer' },
  providers: [{ provider: 'claude', ready: true, problem: null, detail: null, loginHelps: true }],
  acceptsLogins: false,
  browserSignIn: false,
  cloud: false,
  workspacesDir: '/home/me/workspaces',
  os: null,
  lastSeenAt: null,
};

const PROVIDERS = [
  { id: 'claude', name: 'Claude Code' },
  { id: 'codex', name: 'Codex' },
  { id: 'antigravity', name: 'Antigravity' },
  { id: 'cursor', name: 'Cursor' },
];

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

async function mount(node: ReactNode, width = 900): Promise<HTMLDivElement> {
  await page.viewport(width + 64, 1000);
  container = document.createElement('div');
  container.style.width = `${width}px`;
  container.style.padding = '16px';
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(<QueryClientProvider client={client}>{node}</QueryClientProvider>)
  );
  return container;
}

async function shot(el: Element, name: string): Promise<void> {
  for (const node of el.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/${name}.png`, element: el });
}

function dialog(): HTMLElement {
  const found = document.querySelector<HTMLElement>('[role="dialog"]');
  if (!found) throw new Error('no dialog');
  return found;
}

it('agent settings: the AI provider row beside the device', async () => {
  managedAgents.machines.mockResolvedValue([LAPTOP]);
  managedAgents.advancedConfigSchema.mockResolvedValue({ claude: [] });
  const el = await mount(<ManagedAgentPage agent={AGENT} serviceGrants={false} />);
  await vi.waitFor(() => expect(el.textContent).toContain('Runs on laptop'));
  await shot(el, 'settings-page');
});

it('agent profile: its actions', async () => {
  const el = await mount(
    <div className="flex gap-2">
      <AgentProfileActions
        desiredState="running"
        busy={false}
        onToggleState={() => {}}
        onMove={() => {}}
        onChangeProvider={() => {}}
      />
    </div>,
    240
  );
  await shot(el, 'profile-actions');
});

it('the Change AI provider dialog', async () => {
  const reports: Record<string, { ready: boolean; problem: string | null } | undefined> = {
    claude: { ready: true, problem: null },
    codex: { ready: true, problem: null },
    antigravity: { ready: false, problem: 'not logged in' },
  };
  const options: ChangeProviderOption[] = PROVIDERS.map((p) => ({
    ...p,
    ...providerReadiness(p.name, reports[p.id]),
  }));
  await mount(
    <Dialog open>
      <DialogContent>
        <ChangeProviderModal
          agentName="pm-agent"
          currentProviderId="claude"
          currentProviderName="Claude Code"
          machineName="laptop"
          options={options}
          optionsError={null}
          saving={false}
          saveError={null}
          onChange={async () => {}}
          onClose={() => {}}
        />
      </DialogContent>
    </Dialog>
  );
  await act(async () =>
    [...dialog().querySelectorAll<HTMLElement>('[role="radio"]')]
      .find((r) => r.textContent?.includes('Codex'))
      ?.click()
  );
  await shot(dialog(), 'change-provider-dialog');
});

function target(
  id: string,
  name: string,
  kind: string,
  state: string,
  rest: MoveAgentMachine['rest'],
  reports: Record<string, { ready: boolean; problem: string | null }>
): MoveAgentMachine {
  const placed = moveTargetOn({
    state,
    rest,
    report: (provider) => reports[provider],
    provider: PROVIDERS[0]!,
    offered: PROVIDERS,
  });
  return {
    id,
    name,
    kind,
    state,
    rest,
    thisComputer: false,
    selectable: placed.selectable,
    selectabilityTone: placed.tone,
    selectabilityLine: placed.line,
    namesake: null,
    otherProviders: placed.otherProviders,
  };
}

it('the Move dialog: a device without the provider, and a sleeping Switch Cloud box', async () => {
  const ready = { ready: true, problem: null };
  const machines = [
    target('box', 'Switch Cloud', 'ec2', 'offline', 'asleep', { claude: ready, codex: ready }),
    target('desk', 'studio-mac', 'console', 'online', null, { codex: ready, antigravity: ready }),
    target('old', 'old-laptop', 'console', 'offline', null, { claude: ready }),
  ];
  await mount(
    <Dialog open>
      <DialogContent>
        <MoveAgentModal
          agentName="pm-agent"
          currentMachineName="laptop"
          workingDirectory="/work/pm"
          machines={machines}
          machinesError={null}
          moving={false}
          moveError={null}
          onMove={async () => {}}
          onClose={() => {}}
        />
      </DialogContent>
    </Dialog>
  );
  await shot(dialog(), 'move-dialog');
  await act(async () =>
    [...dialog().querySelectorAll<HTMLElement>('[role="radio"]')]
      .find((r) => r.textContent?.includes('studio-mac'))
      ?.click()
  );
  await shot(dialog(), 'move-dialog-switching-provider');
});
