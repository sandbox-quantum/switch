// @vitest-environment jsdom
import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';

const signedIn = vi.hoisted(() => ({ user: 'ada', workspace: 'w-a' }));
const rpc = vi.hoisted(() => ({ managedAgents: { agentSecretRequests: vi.fn() } }));
vi.mock('@renderer/lib/ipc', () => ({ rpc }));
vi.mock('@renderer/utils/logger', () => ({ log: { warn: vi.fn() } }));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { statusFor: () => ({ user: { id: signedIn.user } }) },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => signedIn.workspace },
}));
vi.mock('./use-managed-agents', () => ({
  useManagedAgents: () => ({ data: [{ agentId: 'agent-1' }] }),
}));
vi.mock('./agent-secrets-tab', () => ({
  useSecretAnswers: () => ({
    sealing: { ready: true, note: null },
    give: vi.fn(),
    decline: vi.fn(),
  }),
}));

const { ChatSecretRequest } = await import('./chat-secret-request');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const ADA_REQUEST: AgentSecretRequest = {
  request_id: 'r-1',
  agent_id: 'agent-1',
  agent_name: 'helper',
  name: 'ADA_PRIVATE_KEY',
  purpose: 'for Ada alone',
  requested_at: '2026-12-01T00:00:00Z',
  expires_at: '2099-12-08T00:00:00Z',
};

let unmount: () => void = () => {};
afterEach(() => {
  unmount();
  localStorage.clear();
  rpc.managedAgents.agentSecretRequests.mockReset();
  Object.assign(signedIn, { user: 'ada', workspace: 'w-a' });
});

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 10)));

describe('a secret request card in a chat', () => {
  it("drops the previous owner's request details once the person or workspace changes", async () => {
    rpc.managedAgents.agentSecretRequests
      .mockResolvedValueOnce([ADA_REQUEST])
      .mockResolvedValueOnce([]);
    const host = document.createElement('div');
    const root = createRoot(host);
    const client = new QueryClient();
    const render = () =>
      act(async () => {
        root.render(
          createElement(
            QueryClientProvider,
            { client },
            createElement(ChatSecretRequest, {
              serverId: 's1',
              agentId: 'agent-1',
              requestId: 'r-1',
              askedAt: '2026-12-01T00:00:00Z',
              expiresAt: '2099-12-08T00:00:00Z',
              answer: null,
              asker: { name: 'helper', ownerName: 'Ada', ownedByViewer: true },
            })
          )
        );
      });
    await render();
    unmount = () => act(() => root.unmount());
    await settle();
    expect(host.textContent).toContain('ADA_PRIVATE_KEY');
    expect(host.textContent).toContain('for Ada alone');

    Object.assign(signedIn, { user: 'bob', workspace: 'w-b' });
    await render();
    await settle();

    expect(rpc.managedAgents.agentSecretRequests).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain('ADA_PRIVATE_KEY');
    expect(host.textContent).not.toContain('for Ada alone');
    expect(host.textContent).toContain('helper');
  });
});
