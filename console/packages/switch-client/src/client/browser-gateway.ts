import { chatErrorBodySchema } from '../contracts/chats';
import type { ChatsRequest } from './chats-client';

/** A gateway call that failed: Switch could not be reached, refused it, or answered with an error. */
export class GatewayRequestError extends Error {
  constructor(
    readonly kind: 'network' | 'unauthorized' | 'http',
    message: string,
    /** 0 when Switch did not answer. */
    readonly status: number,
    /** The code of a refusal the route explained, such as `NOT_A_MEMBER`; null for any other. */
    readonly apiCode: string | null
  ) {
    super(message);
    this.name = 'GatewayRequestError';
  }
}

async function refusal(response: Response): Promise<GatewayRequestError> {
  const text = await response.text().catch(() => '');
  let parsed: unknown = null;
  try {
    parsed = JSON.parse(text);
  } catch {
    // Not JSON: a proxy's page, say. The status says what happened.
  }
  const coded = chatErrorBodySchema.safeParse(parsed);
  if (coded.success)
    return new GatewayRequestError(
      'http',
      coded.data.detail.message,
      response.status,
      coded.data.detail.code
    );
  const detail = (parsed as { detail?: unknown } | null)?.detail;
  const message =
    typeof detail === 'string' && detail ? detail : `Switch answered ${response.status}.`;
  return new GatewayRequestError(
    response.status === 401 ? 'unauthorized' : 'http',
    message,
    response.status,
    null
  );
}

export type BrowserGatewayCall = (
  path: string,
  request: ChatsRequest & { signal?: AbortSignal }
) => Promise<Response>;

/**
 * Calls gateway routes from a page served on Switch's own address, with the
 * browser's sign-in cookie, raising a {@link GatewayRequestError} for any
 * failure. `base` is where the gateway is mounted (`/gateway`); `headers` go
 * on every request, such as the header naming the client app.
 */
export function browserGateway(options: {
  base: string;
  headers: Record<string, string>;
}): BrowserGatewayCall {
  return async (path, request) => {
    const json = request.body !== undefined;
    let response: Response;
    try {
      response = await fetch(`${options.base}${path}`, {
        method: request.method ?? 'GET',
        credentials: 'include',
        headers: json
          ? { 'Content-Type': 'application/json', ...options.headers }
          : options.headers,
        body: request.formData ?? (json ? JSON.stringify(request.body) : undefined),
        signal: request.signal,
      });
    } catch (error) {
      if (request.signal?.aborted) throw error;
      throw new GatewayRequestError(
        'network',
        error instanceof Error ? error.message : String(error),
        0,
        null
      );
    }
    if (!response.ok) throw await refusal(response);
    return response;
  };
}

/**
 * Opens one of the gateway's live feeds (`chatEventsPath`, `activityEventsPath`)
 * from a page on Switch's address. Any answer but a sign-in refusal is handed
 * back as it is, for the stream to judge (a refused or missing feed included).
 */
export function browserFeed(options: {
  base: string;
  headers: Record<string, string>;
}): (path: string, signal: AbortSignal) => Promise<Response> {
  return async (path, signal) => {
    const response = await fetch(`${options.base}${path}`, {
      credentials: 'include',
      headers: options.headers,
      signal,
    });
    if (response.status === 401)
      throw new GatewayRequestError('unauthorized', 'You are signed out.', 401, null);
    return response;
  };
}
