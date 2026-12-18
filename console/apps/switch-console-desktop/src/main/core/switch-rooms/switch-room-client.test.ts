import {
  parseRelayAuthorization,
  RELAY_PROOF_HEADER,
  relayKey,
  relayProof,
} from '@sandboxaq/switch-agent-runtime';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { postRoomMessage } from './switch-room-client';

afterEach(() => {
  vi.unstubAllGlobals();
});

/** A relay that proves itself for `token`, or answers as a squatter would. */
function relayAnswering(token: string, prove: boolean) {
  const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
    const authorization = (init.headers as Record<string, string>).Authorization;
    const parsed = parseRelayAuthorization(authorization);
    const headers: Record<string, string> = {};
    if (prove && parsed) headers[RELAY_PROOF_HEADER] = relayProof(relayKey(token), parsed.nonce);
    return new Response('{}', { status: parsed ? 200 : 401, headers });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

describe('postRoomMessage', () => {
  const relayCreds = {
    agentId: 'agent-1',
    apiEndpoint: 'http://127.0.0.1:4111',
    token: 'swlr_relay-token',
  };

  it('signs a post to an agent controller’s relay, and never sends the relay token', async () => {
    const fetchMock = relayAnswering(relayCreds.token, true);
    await postRoomMessage(relayCreds, 'room-1', 'hello');
    const init = fetchMock.mock.calls[0]![1];
    expect(JSON.stringify(init)).not.toContain(relayCreds.token);
    expect((init.headers as Record<string, string>).Authorization).toMatch(/^SwitchRelay-v1 /);
  });

  it('fails when the answer does not carry the relay’s proof', async () => {
    relayAnswering(relayCreds.token, false);
    await expect(postRoomMessage(relayCreds, 'room-1', 'hello')).rejects.toThrow(/did not prove/);
  });

  it('still posts with a Switch API key as a bearer', async () => {
    const fetchMock = vi.fn(async () => new Response('{}', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    await postRoomMessage(
      { agentId: 'agent-1', apiEndpoint: 'https://switch.example', token: 'swk_key' },
      'room-1',
      'hello'
    );
    expect(fetchMock.mock.calls[0]).toMatchObject([
      'https://switch.example/agents/agent-1/message',
      { headers: { Authorization: 'Bearer swk_key' } },
    ]);
  });
});
