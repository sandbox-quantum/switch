import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import { describe, expect, it } from 'vitest';
import { withSeen } from './seen-secret-requests';

function request(id: string, at: string): AgentSecretRequest {
  return {
    request_id: id,
    agent_id: 'agent-1',
    agent_name: 'helper',
    name: `KEY_${id}`,
    purpose: `for ${id}`,
    requested_at: at,
    expires_at: at,
  };
}

describe('withSeen', () => {
  it('keeps each request once per server, newest first', () => {
    const first = withSeen([], 's1', [request('a', '2026-12-01T00:00:00Z')]);
    const next = withSeen(first, 's1', [
      request('a', '2026-12-01T00:00:00Z'),
      request('b', '2026-12-02T00:00:00Z'),
    ]);
    const other = withSeen(next, 's2', [request('a', '2026-11-30T00:00:00Z')]);

    expect(other.map((each) => `${each.serverId}:${each.requestId}`)).toEqual([
      's1:b',
      's1:a',
      's2:a',
    ]);
    expect(other[0]).toMatchObject({ name: 'KEY_b', purpose: 'for b' });
  });

  it('keeps only the newest few hundred', () => {
    const many = Array.from({ length: 400 }, (_, i) =>
      request(`r${i}`, new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString())
    );
    const seen = withSeen([], 's1', many);
    expect(seen).toHaveLength(300);
    expect(seen[0]!.requestId).toBe('r399');
  });
});
