import { describe, expect, it, vi } from 'vitest';
import {
  agentFetch,
  parseRelayAuthorization,
  RELAY_PROOF_HEADER,
  RelayNotProvenError,
  relayKey,
  relayProof,
  relayRequestValid,
  signRelayRequest,
} from './relay-auth';

const TOKEN = 'swlr_test-token';

/** A relay's answer: with its proof for the request's nonce when `prove`, as `key` makes it. */
function answering(status: number, prove: boolean, key = relayKey(TOKEN)) {
  return vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
    const authorization = (init!.headers as Record<string, string>).Authorization;
    const parsed = parseRelayAuthorization(authorization);
    const headers: Record<string, string> = { 'content-type': 'application/json' };
    if (prove && parsed) headers[RELAY_PROOF_HEADER] = relayProof(key, parsed.nonce);
    return new Response(JSON.stringify({ ok: true }), { status, headers });
  });
}

describe('signing a relay request', () => {
  it('names the agent, never carries the token, and is valid only for its method and path', () => {
    const signed = signRelayRequest(TOKEN, 'agent-1', 'POST', '/agents/agent-1/ops/x?y=1');
    expect(signed.authorization).not.toContain(TOKEN);
    const parsed = parseRelayAuthorization(signed.authorization)!;
    expect(parsed.agentId).toBe('agent-1');
    const key = relayKey(TOKEN);
    expect(relayRequestValid(key, parsed, 'POST', '/agents/agent-1/ops/x?y=1')).toBe(true);
    expect(relayRequestValid(key, parsed, 'GET', '/agents/agent-1/ops/x?y=1')).toBe(false);
    expect(relayRequestValid(key, parsed, 'POST', '/agents/agent-1/ops/z')).toBe(false);
    expect(
      relayRequestValid(relayKey('swlr_other'), parsed, 'POST', '/agents/agent-1/ops/x?y=1')
    ).toBe(false);
    expect(signed.proven(relayProof(key, parsed.nonce))).toBe(true);
    expect(signed.proven(relayProof(relayKey('swlr_other'), parsed.nonce))).toBe(false);
    expect(signed.proven(null)).toBe(false);
  });

  it('reads nothing that is not its own scheme', () => {
    expect(parseRelayAuthorization(`Bearer ${TOKEN}`)).toBeNull();
    expect(parseRelayAuthorization('SwitchRelay-v1 agent=a,ts=x,nonce=n,mac=m')).toBeNull();
  });
});

describe('agentFetch', () => {
  it('sends a Switch credential as a bearer, as before, and reads the answer as it is', async () => {
    const fetchImpl = vi.fn(
      async (_url: string | URL | Request, _init?: RequestInit) =>
        new Response('{}', { status: 200 })
    );
    const response = await agentFetch(
      { token: 'swk_switch-key', agentId: 'agent-1' },
      'https://switch.example/agents/agent-1/ops',
      { headers: { 'X-Other': '1' } },
      fetchImpl
    );
    expect(response.status).toBe(200);
    expect(fetchImpl.mock.calls[0]![1]).toMatchObject({
      headers: { Authorization: 'Bearer swk_switch-key', 'X-Other': '1' },
    });
  });

  it('signs a relay request and passes back an answer the relay proved', async () => {
    const fetchImpl = answering(200, true);
    const response = await agentFetch(
      { token: TOKEN, agentId: 'agent-1' },
      'http://127.0.0.1:1234/agents/agent-1/ops',
      {},
      fetchImpl
    );
    expect(response.status).toBe(200);
    const init = fetchImpl.mock.calls[0]![1]!;
    expect(JSON.stringify(init)).not.toContain(TOKEN);
    expect(init.redirect).toBe('error');
  });

  it('throws for an answer without the relay’s proof, or with a wrong one, whatever its status', async () => {
    for (const fetchImpl of [
      answering(200, false),
      answering(401, false),
      answering(200, true, relayKey('swlr_other')),
    ])
      await expect(
        agentFetch(
          { token: TOKEN, agentId: 'agent-1' },
          'http://127.0.0.1:1234/agents/agent-1/ops',
          {},
          fetchImpl
        )
      ).rejects.toBeInstanceOf(RelayNotProvenError);
  });
});
