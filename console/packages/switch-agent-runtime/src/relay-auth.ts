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
 *
 * A refusal the relay can make only with the agent's key (a bad MAC, a stale or
 * reused signature, an agent it no longer runs) carries a refusal proof bound
 * to its status and code, so the agent host can take it as final. A refusal it
 * cannot prove (an agent it does not know at all, or a 503 while it starts
 * before it has read the agent's token back) is indistinguishable from a
 * squatter's answer: the agent host reads none of it and retries.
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

/** The response header naming why the relay refused a request, beside its refusal proof. */
export const RELAY_REFUSAL_HEADER = 'x-switch-relay-refusal';

/**
 * Why the relay refused a signed request, when it can prove the refusal.
 * `signature_stale` and `signature_reused` are answered by signing again;
 * the others are final for this agent host.
 */
export const RELAY_REFUSAL_CODES = [
  'signature_invalid',
  'signature_stale',
  'signature_reused',
  'agent_not_assigned',
] as const;
export type RelayRefusalCode = (typeof RELAY_REFUSAL_CODES)[number];

/** Refusals a fresh signature answers. */
export function resignable(code: RelayRefusalCode): boolean {
  return code === 'signature_stale' || code === 'signature_reused';
}

function isRefusalCode(value: string | null | undefined): value is RelayRefusalCode {
  return (RELAY_REFUSAL_CODES as readonly string[]).includes(value ?? '');
}

/**
 * An answer without the relay's proof: it may be another process holding the
 * relay's port while the controller restarts, so nothing in it is read.
 * Unlike a failure to connect, something answered; callers log it loudly and
 * retry, as the port is the real relay's again once the controller is back.
 */
export class RelayNotProvenError extends Error {
  constructor(
    endpoint: string,
    /**
     * The status of the unproven answer, null on the hub's socket; the
     * relay's own unprovable refusals are 401 and 503.
     */
    readonly status: number | null,
    /** What was wrong with it, as `answered <status> <detail>` reads. */
    detail: string,
    /** Whether it carried a proof that is wrong, rather than none. */
    readonly wrongProof: boolean
  ) {
    super(
      `The agent controller relay at ${endpoint} answered${status === null ? '' : ` ${status}`} ${detail}, so it did not prove it is this agent's controller. ` +
        `${unprovenCause(status, wrongProof)} Nothing was sent with the token, and its answer was not read.`
    );
    this.name = 'RelayNotProvenError';
  }
}

function unprovenCause(status: number | null, wrongProof: boolean): string {
  const squatter = 'another process holds its port while the controller restarts';
  if (wrongProof)
    return `Either ${squatter}, or the controller holds another token for this agent.`;
  if (status === 503)
    return `Either the controller is starting and has not read this agent's token back yet, or ${squatter}.`;
  if (status === 401)
    return `Either the controller does not know this agent (it is not assigned to this machine, or its token was replaced), the controller is older than this agent host, or ${squatter}.`;
  return `Either ${squatter}, or the controller is older than this agent host.`;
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

/**
 * The proof the relay gives with a refusal it can prove: bound to its status
 * and code, so it cannot be passed off as the proof of an answer.
 */
export function relayRefusalProof(
  key: Buffer,
  nonce: string,
  status: number,
  code: RelayRefusalCode
): string {
  return mac(key, `refusal\n${status}\n${code}\n${nonce}`);
}

function sameText(given: string | null | undefined, expected: string): boolean {
  if (!given) return false;
  const a = Buffer.from(given);
  const b = Buffer.from(expected);
  return a.length === b.length && timingSafeEqual(a, b);
}

/** A signed request: the `Authorization` value, and how to check the relay's answer. */
export type SignedRelayRequest = {
  authorization: string;
  nonce: string;
  /** Whether `proof` is the relay's for this request. */
  proven: (proof: string | null | undefined) => boolean;
  /** Whether `proof` is the relay's for refusing this request with `status` and `code`. */
  provenRefusal: (
    proof: string | null | undefined,
    status: number,
    code: RelayRefusalCode
  ) => boolean;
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
  const expected = relayProof(key, nonce);
  return {
    authorization: `${RELAY_AUTH_SCHEME} agent=${agentId},ts=${now},nonce=${nonce},mac=${signature}`,
    nonce,
    proven: (proof) => sameText(proof, expected),
    provenRefusal: (proof, status, code) =>
      sameText(proof, relayRefusalProof(key, nonce, status, code)),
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
 * before. Sets `Authorization`; the caller must not.
 *
 * A refusal the relay proved is returned like any answer, for the caller to
 * take as final, except a stale or reused signature, which is signed again
 * and sent once more when the body can be sent twice. Throws
 * `RelayNotProvenError` for an answer without the relay's proof.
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
  const resendable = !(init.body instanceof ReadableStream);
  for (let attempt = 0; ; attempt++) {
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
    const proof = response.headers.get(RELAY_PROOF_HEADER);
    if (signed.proven(proof)) return response;
    const code = response.headers.get(RELAY_REFUSAL_HEADER);
    if (isRefusalCode(code) && signed.provenRefusal(proof, response.status, code)) {
      if (!resignable(code) || attempt > 0 || !resendable) return response;
      await response.body?.cancel().catch(() => {});
      continue;
    }
    await response.body?.cancel().catch(() => {});
    throw new RelayNotProvenError(
      target.origin,
      response.status,
      proof === null ? 'with no proof' : 'with a proof that is wrong',
      proof !== null
    );
  }
}
