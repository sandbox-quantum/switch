import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto';

/**
 * Authentication between an agent host and its agent controller's local relay.
 *
 * The relay listens on a loopback port that any local process can bind while
 * the controller restarts. So an agent host never sends its relay token: each
 * request carries a MAC made with a key derived from the token, over the
 * method, path, agent, time and a fresh nonce, and the relay answers with a
 * proof over that nonce made with the same key. A response without a good
 * proof is not the relay's, and is not read. The hub's WebSocket carries the
 * same request header on its upgrade, and its proof as the first frame.
 *
 * The relay refuses a request signed before it started listening: one signed
 * while the port was free may have been taken by whoever held it, and must not
 * be accepted when the real relay is back on the same port.
 */

/** Every token a relay mints starts with this, which tells it apart from a Switch credential. */
export const RELAY_TOKEN_PREFIX = 'swlr_';
/** The `Authorization` scheme of a signed relay request. */
export const RELAY_AUTH_SCHEME = 'SwitchRelay-v1';
/** The response header carrying the relay's proof. */
export const RELAY_PROOF_HEADER = 'x-switch-relay-proof';
/** How old a signed request may be when it reaches the relay. */
export const RELAY_AUTH_MAX_AGE_MS = 60_000;
/** How far ahead of the relay's clock a signed request may be (one machine: none, bar rounding). */
export const RELAY_AUTH_MAX_SKEW_MS = 5_000;

/** A response that does not carry the relay's proof: another process holds its port, or the controller is older. */
export class RelayNotProvenError extends Error {
  constructor(endpoint: string, detail: string) {
    super(
      `The agent controller relay at ${endpoint} did not prove it is this agent's controller (${detail}). ` +
        'Another process may hold its port while the controller restarts, or the controller is older than this agent host; nothing was sent with the token, and its answer was not read.'
    );
    this.name = 'RelayNotProvenError';
  }
}

export function isRelayToken(token: string): boolean {
  return token.startsWith(RELAY_TOKEN_PREFIX);
}

/** The key both sides derive from a relay token. The relay keeps only this, never the token. */
export function relayKey(token: string): Buffer {
  return createHash('sha256').update(token).digest();
}

function mac(key: Buffer, text: string): string {
  return createHmac('sha256', key).update(text).digest('base64url');
}

function requestText(fields: {
  method: string;
  path: string;
  agentId: string;
  ts: number;
  nonce: string;
}): string {
  return [
    'request',
    fields.method.toUpperCase(),
    fields.path,
    fields.agentId,
    fields.ts,
    fields.nonce,
  ].join('\n');
}

/** The proof the relay gives for a request's nonce. */
export function relayProof(key: Buffer, nonce: string): string {
  return mac(key, `relay\n${nonce}`);
}

/** A signed request: the `Authorization` value, and how to check the relay's answer. */
export type SignedRelayRequest = {
  authorization: string;
  nonce: string;
  /** Whether `proof` is the relay's for this request. */
  proven: (proof: string | null | undefined) => boolean;
};

/** Signs one request to the relay. `path` is the path and query exactly as sent. */
export function signRelayRequest(
  token: string,
  agentId: string,
  method: string,
  path: string
): SignedRelayRequest {
  const now = Date.now();
  const key = relayKey(token);
  const nonce = randomBytes(16).toString('base64url');
  const signature = mac(key, requestText({ method, path, agentId, ts: now, nonce }));
  const expected = Buffer.from(relayProof(key, nonce));
  return {
    authorization: `${RELAY_AUTH_SCHEME} agent=${agentId},ts=${now},nonce=${nonce},mac=${signature}`,
    nonce,
    proven: (proof) => {
      if (!proof) return false;
      const given = Buffer.from(proof);
      return given.length === expected.length && timingSafeEqual(given, expected);
    },
  };
}

export type ParsedRelayAuthorization = { agentId: string; ts: number; nonce: string; mac: string };

/** The fields of a signed `Authorization` value; null when it is not one. */
export function parseRelayAuthorization(header: string): ParsedRelayAuthorization | null {
  if (!header.startsWith(`${RELAY_AUTH_SCHEME} `)) return null;
  const fields = new Map<string, string>();
  for (const part of header.slice(RELAY_AUTH_SCHEME.length + 1).split(',')) {
    const at = part.indexOf('=');
    if (at <= 0) return null;
    fields.set(part.slice(0, at).trim(), part.slice(at + 1).trim());
  }
  const agentId = fields.get('agent');
  const ts = Number(fields.get('ts'));
  const nonce = fields.get('nonce');
  const signature = fields.get('mac');
  if (!agentId || !Number.isSafeInteger(ts) || !nonce || !signature) return null;
  if (!/^[A-Za-z0-9_-]{16,64}$/.test(nonce)) return null;
  return { agentId, ts, nonce, mac: signature };
}

/** Whether `parsed` is a good MAC with `key` for this method and path (the relay's side). */
export function relayRequestValid(
  key: Buffer,
  parsed: ParsedRelayAuthorization,
  method: string,
  path: string
): boolean {
  const expected = Buffer.from(mac(key, requestText({ method, path, ...parsed })));
  const given = Buffer.from(parsed.mac);
  return given.length === expected.length && timingSafeEqual(given, expected);
}

/**
 * `fetch` for a request made as an agent: to a relay (a relay token), signed
 * and its answer checked; to Switch itself, with the token as a bearer as
 * before. Sets `Authorization`; the caller must not. Throws
 * `RelayNotProvenError` for a relay answer without the relay's proof.
 */
export async function agentFetch(
  credential: { token: string; agentId: string },
  url: string,
  init: Omit<RequestInit, 'headers'> & { headers?: Record<string, string> },
  fetchImpl: typeof fetch = fetch
): Promise<Response> {
  if (!isRelayToken(credential.token))
    return fetchImpl(url, {
      ...init,
      headers: { ...init.headers, Authorization: `Bearer ${credential.token}` },
    });
  const target = new URL(url);
  const signed = signRelayRequest(
    credential.token,
    credential.agentId,
    init.method ?? 'GET',
    `${target.pathname}${target.search}`
  );
  // A redirect would be answered by someone else, with nothing to check it by.
  const response = await fetchImpl(url, {
    ...init,
    headers: { ...init.headers, Authorization: signed.authorization },
    redirect: 'error',
  });
  if (!signed.proven(response.headers.get(RELAY_PROOF_HEADER))) {
    await response.body?.cancel().catch(() => {});
    throw new RelayNotProvenError(
      target.origin,
      `${response.status} ${response.headers.has(RELAY_PROOF_HEADER) ? 'with a proof that is wrong' : 'with no proof'}`
    );
  }
  return response;
}
