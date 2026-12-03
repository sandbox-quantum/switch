import { describe, expect, it, vi } from 'vitest';
import {
  agentFetch,
  parseRelayAuthorization,
  RELAY_PROOF_HEADER,
  RELAY_REFUSAL_HEADER,
  RelayNotProvenError,
  type RelayRefusalCode,
  relayKey,
  relayProof,
  relayRefusalProof,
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
    await expect(
      agentFetch(
        { token: TOKEN, agentId: 'agent-1' },
        'http://127.0.0.1:1234/agents/agent-1/ops',
        {},
        answering(503, false)
      )
    ).rejects.toMatchObject({ name: 'RelayNotProvenError', status: 503, wrongProof: false });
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

/** A relay that refuses each request with `codes[i]` in turn, proved as `key` makes it, then answers 200. */
function refusing(codes: RelayRefusalCode[], key = relayKey(TOKEN)) {
  let call = 0;
  return vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
    const parsed = parseRelayAuthorization(
      (init!.headers as Record<string, string>).Authorization
    )!;
    const code = codes[call++];
    if (code === undefined)
      return new Response('{}', {
        status: 200,
        headers: { [RELAY_PROOF_HEADER]: relayProof(key, parsed.nonce) },
      });
    return new Response(JSON.stringify({ detail: code }), {
      status: 401,
      headers: {
        [RELAY_PROOF_HEADER]: relayRefusalProof(key, parsed.nonce, 401, code),
        [RELAY_REFUSAL_HEADER]: code,
      },
    });
  });
}

describe('a refusal the relay proves', () => {
  const credential = { token: TOKEN, agentId: 'agent-1' };
  const url = 'http://127.0.0.1:1234/agents/agent-1/ops/post_message';

  it('is returned as the final answer, without asking again, when signing again cannot help', async () => {
    for (const code of ['agent_not_assigned', 'signature_invalid'] as const) {
      const fetchImpl = refusing([code]);
      const response = await agentFetch(credential, url, { method: 'POST' }, fetchImpl);
      expect(response.status).toBe(401);
      expect(response.headers.get(RELAY_REFUSAL_HEADER)).toBe(code);
      expect(fetchImpl).toHaveBeenCalledTimes(1);
    }
  });

  it('for a stale or reused signature, is answered by signing again, once', async () => {
    for (const code of ['signature_stale', 'signature_reused'] as const) {
      const once = refusing([code]);
      expect((await agentFetch(credential, url, { method: 'POST', body: '{}' }, once)).status).toBe(
        200
      );
      expect(once).toHaveBeenCalledTimes(2);
      const nonces = once.mock.calls.map(
        (call) =>
          parseRelayAuthorization((call[1]!.headers as Record<string, string>).Authorization)!.nonce
      );
      expect(nonces[0]).not.toBe(nonces[1]);
      const twice = refusing([code, code]);
      expect((await agentFetch(credential, url, { method: 'POST' }, twice)).status).toBe(401);
      expect(twice).toHaveBeenCalledTimes(2);
    }
  });

  it('is not signed again when the body cannot be sent twice', async () => {
    const fetchImpl = refusing(['signature_stale']);
    const body = new ReadableStream({
      start: (controller) => controller.close(),
    });
    const response = await agentFetch(credential, url, { method: 'POST', body }, fetchImpl);
    expect(response.status).toBe(401);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it('is not believed when its proof is for another status or code, or another key', async () => {
    const key = relayKey(TOKEN);
    const forged = (proof: (nonce: string) => string, code: string) =>
      vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
        const parsed = parseRelayAuthorization(
          (init!.headers as Record<string, string>).Authorization
        )!;
        return new Response('{}', {
          status: 401,
          headers: { [RELAY_PROOF_HEADER]: proof(parsed.nonce), [RELAY_REFUSAL_HEADER]: code },
        });
      });
    for (const fetchImpl of [
      forged(
        (nonce) => relayRefusalProof(key, nonce, 403, 'agent_not_assigned'),
        'agent_not_assigned'
      ),
      forged(
        (nonce) => relayRefusalProof(key, nonce, 401, 'signature_stale'),
        'agent_not_assigned'
      ),
      forged(
        (nonce) => relayRefusalProof(relayKey('swlr_other'), nonce, 401, 'agent_not_assigned'),
        'agent_not_assigned'
      ),
      forged((nonce) => relayRefusalProof(key, nonce, 401, 'agent_not_assigned'), 'made_up'),
    ])
      await expect(agentFetch(credential, url, {}, fetchImpl)).rejects.toMatchObject({
        name: 'RelayNotProvenError',
        wrongProof: true,
      });
  });
});
