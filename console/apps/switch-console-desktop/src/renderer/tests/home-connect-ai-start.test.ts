// @vitest-environment jsdom
/**
 * Home with no switch-buddy: it offers to start one with a provider already
 * signed in on this computer, in one click, and only otherwise to connect one.
 */
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  offered: true,
  showModal: vi.fn(),
  report: vi.fn(),
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc: {} }));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ switch_buddy: state.offered, agent_management: true }),
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({ showModal: state.showModal }));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: state.report }));
vi.mock('@renderer/features/switch-buddy/open-buddy', () => ({
  askBuddy: vi.fn(),
  openBuddyChat: vi.fn(),
}));

const { ConnectAiPanel } = await import('@renderer/features/switch-servers/home/home-panels');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

async function render(startWith: { id: string; name: string } | null) {
  const container = document.createElement('div');
  const root = createRoot(container);
  await act(async () =>
    root.render(createElement(ConnectAiPanel, { serverId: 's', workspaceId: 'w', startWith }))
  );
  return {
    container,
    button: () => container.querySelector('button')!,
    unmount: () => act(() => root.unmount()),
  };
}

describe('Home with no switch-buddy', () => {
  it('offers to start it with the provider signed in here, in one click', async () => {
    state.offered = true;
    state.showModal.mockClear();
    state.report.mockClear();
    const view = await render({ id: 'claude', name: 'Claude Code' });

    expect(view.container.textContent).toContain('Start switch-buddy with Claude Code');
    expect(view.container.textContent).not.toContain('Connect to an AI provider');
    expect(view.button().textContent).toBe('Start');

    await act(async () => view.button().click());
    expect(state.showModal).toHaveBeenCalledWith(
      'buddySetupModal',
      expect.objectContaining({ serverId: 's', workspaceId: 'w', startWith: 'claude' })
    );
    expect(state.report).toHaveBeenCalledWith(
      'home_action',
      { action: 'start_buddy', chip: 'none' },
      's'
    );
    view.unmount();
  });

  it('offers to connect a provider when none is signed in here', async () => {
    state.offered = true;
    state.showModal.mockClear();
    state.report.mockClear();
    const view = await render(null);

    expect(view.container.textContent).toContain('Connect to an AI provider to get started');
    expect(view.button().textContent).toBe('Connect to AI');

    await act(async () => view.button().click());
    expect(state.showModal).toHaveBeenCalledWith(
      'buddySetupModal',
      expect.objectContaining({ startWith: null })
    );
    expect(state.report).toHaveBeenCalledWith(
      'home_action',
      { action: 'connect_ai', chip: 'none' },
      's'
    );
    view.unmount();
  });

  it('offers nothing it cannot do on a server without switch-buddy', async () => {
    state.offered = false;
    const view = await render(null);
    expect(view.button().disabled).toBe(true);
    view.unmount();
  });
});
