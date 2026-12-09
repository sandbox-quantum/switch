// @vitest-environment jsdom
/**
 * The pending switch-buddy's page, which the sidebar row, the Your Agents card
 * and the intro dialog open: with a provider signed in on this computer it
 * offers to start the buddy with it in one click, otherwise to connect one.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import { agentProviders } from '@shared/core/providers/agent-provider-registry';

const state = vi.hoisted(() => ({
  machines: [] as unknown[],
  showModal: vi.fn(),
}));
vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    embeddedController: { precheckProviders: () => {}, precheckedProviders: async () => null },
  },
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ switch_buddy: true, agent_management: true }),
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ data: [], isSuccess: true }),
  useOwnedMachines: () => ({ data: state.machines }),
}));
vi.mock('@renderer/features/managed-agents/agent-profile', () => ({ AgentProfile: () => null }));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'w' },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { statusFor: () => ({ user: { name: 'Ada', email: null } }) },
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useParams: () => ({ params: { serverId: 's' } }),
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({ showModal: state.showModal }));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: vi.fn() }));
vi.mock('@renderer/features/switch-buddy/open-buddy', () => ({
  BUDDY_CHAT_NAME: 'Welcome',
  openBuddyChat: vi.fn(),
}));

const { switchBuddyView } = await import('@renderer/features/switch-buddy/switch-buddy-view');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/** This computer's providers as its controller reports them: Claude Code ready or not. */
const here = (claude: boolean) => [
  {
    id: 'm-here',
    local: { kind: 'this-computer' },
    providers: agentProviders().map(({ id }) => ({
      provider: id,
      ready: id === 'claude' && claude,
      problem: id === 'claude' && claude ? null : 'not installed',
      detail: null,
      loginHelps: true,
    })),
  },
];

async function render() {
  const container = document.createElement('div');
  const root = createRoot(container);
  await act(async () =>
    root.render(
      createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        createElement(switchBuddyView.MainPanel)
      )
    )
  );
  await act(async () => {});
  const bar = () => container.querySelector('[data-testid="buddy-needs-provider"]')!;
  return {
    bar,
    button: () => bar().querySelector('button')!,
    unmount: () => act(() => root.unmount()),
  };
}

describe('the pending switch-buddy’s page', () => {
  it('starts the buddy with the provider signed in here, in one click', async () => {
    state.machines = here(true);
    state.showModal.mockClear();
    const page = await render();

    expect(page.bar().textContent).toContain('Claude Code is signed in on this computer');
    expect(page.button().textContent).toBe('Start switch-buddy with Claude Code');

    await act(async () => page.button().click());
    expect(state.showModal).toHaveBeenCalledWith(
      'buddySetupModal',
      expect.objectContaining({ serverId: 's', workspaceId: 'w', startWith: 'claude' })
    );
    page.unmount();
  });

  it('asks to connect a provider when none is signed in here', async () => {
    state.machines = here(false);
    state.showModal.mockClear();
    const page = await render();

    expect(page.bar().textContent).toContain('needs an AI provider before it can reply');
    expect(page.button().textContent).toBe('Connect an AI provider');

    await act(async () => page.button().click());
    expect(state.showModal).toHaveBeenCalledWith(
      'buddySetupModal',
      expect.objectContaining({ startWith: null })
    );
    page.unmount();
  });
});
