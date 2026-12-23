import { describe, expect, it } from 'vitest';
import type { ChatsRequest } from './chats-client';
import { WorkspaceClient } from './workspace-client';

function client(
  answer: (path: string, request: ChatsRequest) => unknown = () => ({ warning: null })
) {
  const calls: { path: string; request: ChatsRequest }[] = [];
  const workspace = new WorkspaceClient({
    call: async (path, request) => {
      calls.push({ path, request });
      return new Response(JSON.stringify(answer(path, request)));
    },
  });
  return { workspace, calls };
}

describe('WorkspaceClient path encoding', () => {
  it('sets and clears an organization service for a normal service slug', async () => {
    const { workspace, calls } = client();
    const setting = { enabled: true, locked: false };
    await workspace.setOrganizationService('github', setting);
    await workspace.clearOrganizationService('github');
    expect(calls).toEqual([
      {
        path: '/organizations/current/services/github',
        request: { method: 'PUT', body: setting },
      },
      {
        path: '/organizations/current/services/github',
        request: { method: 'DELETE' },
      },
    ]);
  });

  it('encodes path traversal sequences in organization service names', async () => {
    const { workspace, calls } = client();
    const setting = { enabled: false, locked: true };
    await workspace.setOrganizationService('../../tenants/tenant123', setting);
    await workspace.clearOrganizationService('../../tenants/tenant123');
    expect(calls).toEqual([
      {
        path: '/organizations/current/services/..%2F..%2Ftenants%2Ftenant123',
        request: { method: 'PUT', body: setting },
      },
      {
        path: '/organizations/current/services/..%2F..%2Ftenants%2Ftenant123',
        request: { method: 'DELETE' },
      },
    ]);
  });

  it('encodes tenantId and budgetId in usage and budget routes', async () => {
    const { workspace, calls } = client(() => []);
    const since = new Date('2026-01-01T00:00:00.000Z');
    const until = new Date('2026-01-02T00:00:00.000Z');
    await workspace.usage('t1', since, until);
    await workspace.usage('../../other-endpoint', since, until);
    await workspace.budgets('t1');
    await workspace.budgets('../global');
    await workspace.budgets('../other');
    await workspace.createBudget('t1', {
      agent_id: null,
      metric: 'messages',
      model: '',
      amount_limit: 100,
      period_hours: 24,
    });
    await workspace.createBudget('../global', {
      agent_id: null,
      metric: 'messages',
      model: '',
      amount_limit: 100,
      period_hours: 24,
    });
    await workspace.createBudget('../other', {
      agent_id: null,
      metric: 'messages',
      model: '',
      amount_limit: 100,
      period_hours: 24,
    });
    await workspace.updateBudget('current', 'b1', {
      amount_limit: 200,
      period_hours: 24,
    });
    await workspace.updateBudget('current', '../../other-service/resource', {
      amount_limit: 200,
      period_hours: 24,
    });
    await workspace.updateBudget('../other', '../budget', {
      amount_limit: 200,
      period_hours: 24,
    });
    await workspace.deleteBudget('../other', '../budget');
    expect(calls.map((c) => c.path)).toEqual([
      '/tenants/t1/usage?since=2026-01-01T00%3A00%3A00.000Z&until=2026-01-02T00%3A00%3A00.000Z',
      '/tenants/..%2F..%2Fother-endpoint/usage?since=2026-01-01T00%3A00%3A00.000Z&until=2026-01-02T00%3A00%3A00.000Z',
      '/tenants/t1/budgets',
      '/tenants/..%2Fglobal/budgets',
      '/tenants/..%2Fother/budgets',
      '/tenants/t1/budgets',
      '/tenants/..%2Fglobal/budgets',
      '/tenants/..%2Fother/budgets',
      '/tenants/current/budgets/b1',
      '/tenants/current/budgets/..%2F..%2Fother-service%2Fresource',
      '/tenants/..%2Fother/budgets/..%2Fbudget',
      '/tenants/..%2Fother/budgets/..%2Fbudget',
    ]);
  });
});
