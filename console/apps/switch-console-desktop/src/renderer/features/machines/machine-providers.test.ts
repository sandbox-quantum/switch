// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  MachineDetail,
  MachineProviderDetail,
} from '@shared/core/managed-agents/managed-agents';
import { MachineProviders } from './machine-providers';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const recheckMachineProvider = vi.hoisted(() => vi.fn(async () => ({ operationId: 'op-1' })));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    managedAgents: {
      machineGivenLogins: async () => [],
      recheckMachineProvider,
      machineRecheckOutcome: async () => ({ state: 'pending' }),
    },
  },
}));
vi.mock('@renderer/lib/components/agent-icon', () => ({ AgentIcon: () => null }));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({ useFeatureFlags: () => ({}) }));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: () => {} }),
}));

function provider(patch: Partial<MachineProviderDetail>): MachineProviderDetail {
  return {
    provider: 'claude',
    ready: true,
    problem: null,
    detail: null,
    loginHelps: true,
    version: '2.1.0',
    authSource: 'local',
    checkedAt: '2026-01-01T00:00:00Z',
    ...patch,
  };
}

const machine = {
  id: 'laptop',
  name: 'laptop',
  kind: 'daemon',
  state: 'online',
  providers: [
    provider({}),
    provider({
      provider: 'kiro',
      ready: false,
      problem: 'not installed',
      version: null,
      authSource: null,
    }),
  ],
  acceptsLogins: false,
  browserSignIn: false,
  cloud: false,
  workspacesDir: null,
  os: null,
  local: null,
  lastSeenAt: null,
} as unknown as MachineDetail;

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

describe('MachineProviders', () => {
  it('offers Recheck on a provider reported not installed, and asks the machine to check it', async () => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () =>
      root!.render(
        createElement(
          QueryClientProvider,
          { client: new QueryClient() },
          createElement(MachineProviders, { serverId: 's', machine })
        )
      )
    );
    const recheck = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Recheck AWS Kiro on laptop"]'
    );
    expect(recheck).not.toBeNull();
    expect(recheck!.closest('tr')?.textContent).toContain('Not installed');
    await act(async () => recheck!.click());
    expect(recheckMachineProvider).toHaveBeenCalledWith({
      serverId: 's',
      machineId: 'laptop',
      provider: 'kiro',
    });
  });
});
