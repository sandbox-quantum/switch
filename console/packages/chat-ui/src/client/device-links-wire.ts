import { z } from 'zod';
import type {
  DeviceLink,
  DeviceLinkStart,
  DeviceLinkStarted,
  DeviceLinkTarget,
  SignalDaemonChecked,
} from '../contracts/switch-servers';
import { secondsUntil } from '../model/device-link';

/**
 * The wire shapes of linking a device (`/gateway/messaging-apps/{platform}/links`)
 * and of checking a workspace's own signal-cli daemon, read the same way by
 * Console and the dashboard.
 */

const accountJson = z.object({ number: z.string().nullable(), aci: z.string() });

const startedJson = z.object({
  id: z.string(),
  qr_svg: z.string().min(1),
  expires_at: z.string(),
});

const linkJson = z.object({
  id: z.string(),
  status: z.enum(['waiting_for_scan', 'linked', 'failed', 'expired', 'cancelled']),
  expires_at: z.string(),
  error: z.string().nullable(),
  account: accountJson.nullable(),
  bridge_id: z.string().nullable(),
  confirmation: z.object({ code: z.string(), confirmed: z.boolean() }).nullable(),
});

const checkedJson = z.object({ version: z.string(), accounts: z.array(accountJson) });

/**
 * The body that starts a link: none for the server's own app, the daemon for
 * a workspace's own, and only the connection's id to link one again.
 */
export function deviceLinkBody(target: DeviceLinkTarget): Record<string, unknown> {
  switch (target.kind) {
    case 'official':
      return {};
    case 'own-daemon':
      return {
        own_daemon: {
          daemon_url: target.daemon.daemonUrl,
          daemon_secret: target.daemon.daemonSecret,
        },
      };
    case 'own-connection':
      return { own_bridge_id: target.bridgeId };
  }
}

/**
 * The 201 that starts a link, with the `Date` header it came with. Throws on
 * a body that is not one.
 *
 * How long the code has left is read against the server's `Date`, not this
 * machine's clock: a clock running two minutes fast would otherwise read
 * every code as expired before it is shown. The header has whole seconds, so
 * a second is taken off to stay early. Without a `Date` it falls back to this
 * machine's clock, and says so.
 */
export function deviceLinkStartedFromJson(
  json: unknown,
  serverDate: string | null
): DeviceLinkStarted {
  const body = startedJson.parse(json);
  const expiresAt = Date.parse(body.expires_at);
  if (Number.isNaN(expiresAt)) {
    throw new Error(`The server gave a link an expiry that is not a time: ${body.expires_at}`);
  }
  const serverNow = Date.parse(serverDate ?? '');
  let secondsLeft: number;
  if (Number.isNaN(serverNow)) {
    console.warn(
      'The server sent no Date with a new link, so its countdown follows this machine’s clock'
    );
    secondsLeft = secondsUntil(body.expires_at, Date.now());
  } else {
    secondsLeft = Math.max(0, Math.floor((expiresAt - serverNow) / 1000) - 1);
  }
  return { id: body.id, qrSvg: body.qr_svg, secondsLeft };
}

/** A link's state. Throws on a body that is not one, a status it does not know included. */
export function deviceLinkFromJson(json: unknown): DeviceLink {
  const body = linkJson.parse(json);
  return {
    id: body.id,
    status: body.status,
    expiresAt: body.expires_at,
    error: body.error,
    account: body.account,
    bridgeId: body.bridge_id,
    confirmation: body.confirmation,
  };
}

/** What a workspace's own daemon said about itself. Throws on a body that is not that. */
export function signalDaemonCheckedFromJson(json: unknown): SignalDaemonChecked {
  return checkedJson.parse(json);
}

/** The FastAPI refusal's sentence, from `detail` as a string or a structured `detail.message`. */
function refusalMessage(body: unknown): string | null {
  if (body === null || typeof body !== 'object') return null;
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === 'string') return detail;
  if (detail !== null && typeof detail === 'object') {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === 'string') return message;
  }
  return null;
}

/** `retry_after_seconds` beside `detail`, or inside a structured one. */
function retryAfterSeconds(body: unknown): number | null {
  if (body === null || typeof body !== 'object') return null;
  const top = (body as { retry_after_seconds?: unknown }).retry_after_seconds;
  if (typeof top === 'number' && Number.isFinite(top)) return Math.max(0, Math.ceil(top));
  const detail = (body as { detail?: unknown }).detail;
  if (detail !== null && typeof detail === 'object') {
    const inner = (detail as { retry_after_seconds?: unknown }).retry_after_seconds;
    if (typeof inner === 'number' && Number.isFinite(inner)) return Math.max(0, Math.ceil(inner));
  }
  return null;
}

/**
 * A refusal to start a link that the person can act on, from its status and
 * parsed body; null for any other failure, which the caller raises as it
 * raises any other.
 */
export function deviceLinkRefusal(status: number, body: unknown): DeviceLinkStart | null {
  const message = refusalMessage(body);
  if (status === 409) {
    return {
      kind: 'busy',
      message: message ?? 'Another link is under way, so a new one could not start.',
      retryAfterSeconds: retryAfterSeconds(body),
    };
  }
  if (status === 429) {
    return {
      kind: 'rate-limited',
      message: message ?? 'Too many links were started in the last hour.',
      retryAfterSeconds: retryAfterSeconds(body),
    };
  }
  if (status === 422 || status === 502) {
    return {
      kind: 'refused',
      message: message ?? `The server could not start a link (${status}).`,
    };
  }
  return null;
}
