import { describe, expect, it } from 'vitest';
import type { ChatsRequest } from './chats-client';
import { WorkspaceClient } from './workspace-client';

function client(answer: (path: string, request: ChatsRequest) => unknown = () => ({ warning: null })) {
  const calls: { path: string; request: ChatsRequest }[] = [];
  const workspace = new WorkspaceClient({
    call: async (path, request) => {
      calls.push({ path, request });
      return new Response(JSON.stringify(answer(path, request)));
    },
  });
  return { workspace, calls };
}

describe('WorkspaceClient URL encoding', () => {
  it('calls setOrganizationService and clearOrganizationService for legitimate service names', async () => {
    const { workspace, calls } = client();
    await workspace.setOrganizationService('github', { enabled: true, locked: false });
    await workspace.clearOrganizationService('github');

    expect(calls).toEqual([
      {
        path: '/organizations/current/services/github',
        request: { method: 'PUT', body: { enabled: true, locked: false } },
      },
      {
        path: '/organizations/current/services/github',
        request: { method: 'DELETE' },
      },
    ]);
  });

  it('encodes path traversal and special characters in organization service routes', async () => {
    const { workspace, calls } = client();
    await workspace.setOrganizationService('../../other-resource', {
      enabled: false,
      locked: true,
    });
    await workspace.clearOrganizationService('../../other-resource');

    expect(calls).toEqual([
      {
        path: '/organizations/current/services/..%2F..%2Fother-resource',
        request: { method: 'PUT', body: { enabled: false, locked: true } },
      },
      {
        path: '/organizations/current/services/..%2F..%2Fother-resource',
        request: { method: 'DELETE' },
      },
    ]);
  });

  it('encodes tenantId and budgetId in usage and budget routes', async () => {
    const { workspace, calls } = client(() => []);
    const since = new Date('2026-01-01T00:00:00.000Z');
    const until = new Date('2026-01-02T00:00:00.000Z');
    await workspace.usage('../tenant', since, until);
    await workspace.budgets('../tenant');
    await workspace.createBudget('../tenant', {
      agent_id: null,
      metric: 'messages',
      model: '',
      amount_limit: 100,
      period_hours: 24,
    });
    await workspace.updateBudget('../tenant', '../budget', {
      amount_limit: 200,
      period_hours: 24,
    });

    expect(calls.map((c) => c.path)).toEqual([
      '/tenants/..%2Ftenant/usage?since=2026-01-01T00%3A00%3A00.000Z&until=2026-01-02T00%3A00%3A00.000Z',
      '/tenants/..%2Ftenant/budgets',
      '/tenants/..%2Ftenant/budgets',
      '/tenants/..%2Ftenant/budgets/..%2Fbudget',
    ]);
  });
});
