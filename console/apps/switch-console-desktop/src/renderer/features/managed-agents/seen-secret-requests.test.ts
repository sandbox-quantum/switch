import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import { describe, expect, it } from 'vitest';
import { requestsOwner, seenBy, withSeen } from './seen-secret-requests';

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

const ADA = requestsOwner('s1', 'ada', 'w1')!;

describe('withSeen', () => {
  it('keeps each request once per owner, newest first', () => {
    const first = withSeen([], ADA, [request('a', '2026-12-01T00:00:00Z')]);
    const next = withSeen(first, ADA, [
      request('a', '2026-12-01T00:00:00Z'),
      request('b', '2026-12-02T00:00:00Z'),
    ]);

    expect(next.map((each) => each.requestId)).toEqual(['b', 'a']);
    expect(seenBy(next, ADA, 'b')).toEqual({ name: 'KEY_b', purpose: 'for b' });
  });

  it("keeps one person's requests from another person, workspace or server", () => {
    const seen = withSeen([], ADA, [request('a', '2026-12-01T00:00:00Z')]);

    expect(seenBy(seen, requestsOwner('s1', 'bob', 'w1')!, 'a')).toBeNull();
    expect(seenBy(seen, requestsOwner('s1', 'ada', 'w2')!, 'a')).toBeNull();
    expect(seenBy(seen, requestsOwner('s2', 'ada', 'w1')!, 'a')).toBeNull();
    expect(seenBy(seen, requestsOwner('s1', 'ada', null)!, 'a')).toBeNull();
    expect(requestsOwner('s1', null, 'w1')).toBeNull();
  });

  it('keeps only the newest few hundred', () => {
    const many = Array.from({ length: 400 }, (_, i) =>
      request(`r${i}`, new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString())
    );
    const seen = withSeen([], ADA, many);
    expect(seen).toHaveLength(300);
    expect(seen[0]!.requestId).toBe('r399');
  });
});
