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

const { seenSecretRequest } = await import('./seen-secret-requests');
const { PENDING_MS, secretRequestsOwner, useAgentSecretRequests } =
  await import('./use-agent-secret-requests');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function request(id: string): AgentSecretRequest {
  return {
    request_id: id,
    agent_id: 'agent-1',
    agent_name: 'helper',
    name: `KEY_${id}`,
    purpose: `for ${id}`,
    requested_at: '2026-12-01T00:00:00Z',
    expires_at: '2026-12-08T00:00:00Z',
  };
}

let unmount: () => void = () => {};
afterEach(() => {
  unmount();
  vi.useRealTimers();
  localStorage.clear();
  rpc.managedAgents.agentSecretRequests.mockReset();
  Object.assign(signedIn, { user: 'ada', workspace: 'w-a' });
});

async function mount() {
  const shown: { data: AgentSecretRequest[] | null | undefined }[] = [];
  const root = createRoot(document.createElement('div'));
  function Probe() {
    shown.push({ data: useAgentSecretRequests('s1', false).data });
    return null;
  }
  const client = new QueryClient();
  const render = () =>
    act(async () => {
      root.render(createElement(QueryClientProvider, { client }, createElement(Probe)));
    });
  await render();
  unmount = () => act(() => root.unmount());
  return { shown, render };
}

describe('useAgentSecretRequests', () => {
  it("throws away a read that answers after the person or workspace changed, and lists the new one's own", async () => {
    let answerAda: (requests: AgentSecretRequest[]) => void = () => {};
    rpc.managedAgents.agentSecretRequests.mockImplementationOnce(
      () => new Promise((resolve) => (answerAda = resolve))
    );
    rpc.managedAgents.agentSecretRequests.mockResolvedValueOnce([request('bob-1')]);
    const ada = secretRequestsOwner('s1');
    const { shown, render } = await mount();

    Object.assign(signedIn, { user: 'bob', workspace: 'w-b' });
    await act(async () => answerAda([request('ada-1')]));
    const bob = secretRequestsOwner('s1');

    expect(seenSecretRequest(bob, 'ada-1')).toBeNull();
    expect(seenSecretRequest(ada, 'ada-1')).toBeNull();

    await render();
    await act(() => new Promise((resolve) => setTimeout(resolve, 10)));
    expect(rpc.managedAgents.agentSecretRequests).toHaveBeenCalledTimes(2);
    expect(shown.at(-1)!.data?.map((each) => each.request_id)).toEqual(['bob-1']);
    expect(seenSecretRequest(bob, 'bob-1')).toEqual({ name: 'KEY_bob-1', purpose: 'for bob-1' });
    expect(shown.some((each) => each.data?.some((r) => r.request_id === 'ada-1'))).toBe(false);
  });

  it.each([
    ['reads a list with a request waiting again soon', [request('a')], 2],
    ['leaves an empty list alone', [], 1],
  ])('%s', async (_, requests, reads) => {
    vi.useFakeTimers();
    rpc.managedAgents.agentSecretRequests.mockResolvedValue(requests);
    await mount();
    await act(() => vi.advanceTimersByTimeAsync(PENDING_MS + 100));
    expect(rpc.managedAgents.agentSecretRequests).toHaveBeenCalledTimes(reads);
  });
});
