import { KV } from '@main/db/kv';
import { log } from '@main/lib/logger';

/**
 * The id each server reports the signed-in person's usage under
 * (`telemetry_user_id` on its session responses, CHOO-4627), kept per server so
 * an event about that server is sent under the same one (`user_id`). It is the
 * server's own pseudonym for the person — a keyed hash of their account that
 * only that server can work out — not the account, the email or any sign-in
 * detail, and Amplitude counts people by it. A server that reports nothing sends
 * none, and neither does this app for it.
 *
 * Kept beside the session rather than read from it, and forgotten with it: when
 * the session goes (sign-out, a lapsed session, the server removed), and every
 * one of them when sharing is turned off, like the install id.
 */
const store = new KV<{ ids: Record<string, string> }>('telemetry-server-users');

/**
 * What a pseudonym may look like before it is ever sent: the server's are 32
 * hex characters, and the relay takes nothing shorter than five as a user id.
 * Anything else is dropped rather than forwarded, so nothing a server returns
 * by mistake can reach a payload.
 */
const PSEUDONYM = /^[A-Za-z0-9_-]{5,64}$/;

let writes: Promise<void> = Promise.resolve();

/** One write at a time, each after the last whether or not it succeeded. */
function queue(write: () => Promise<void>): Promise<void> {
  writes = writes.catch(() => undefined).then(write);
  return writes;
}

/** Apply `change`, writing only when it changed something: the session is
 * confirmed on every status check, and most confirm what is already kept. */
function update(change: (ids: Record<string, string>) => void): Promise<void> {
  return queue(async () => {
    const ids = (await store.get('ids')) ?? {};
    const before = JSON.stringify(ids);
    change(ids);
    if (JSON.stringify(ids) !== before) await store.setOrThrow('ids', ids);
  });
}

/**
 * Keep the id a server says the person is reported under. `null` — the
 * server reports nothing, or predates the field — forgets any kept before.
 */
export function recordServerUserId(serverId: string, id: unknown): Promise<void> {
  const valid = typeof id === 'string' && PSEUDONYM.test(id) ? id : null;
  return update((ids) => {
    if (valid === null) delete ids[serverId];
    else ids[serverId] = valid;
  });
}

/**
 * {@link recordServerUserId} for the call that just read it: never rejects,
 * since a lost id only costs an event its person.
 */
export async function keepServerUserId(serverId: string, id: unknown): Promise<void> {
  await recordServerUserId(serverId, id).catch((error: unknown) => {
    log.warn('telemetry: could not keep the id a server reports this person under', {
      error: String(error),
    });
  });
}

/** {@link keepServerUserId} from a session response's raw body (`telemetry_user_id`). */
export function keepServerUserIdFrom(serverId: string, body: unknown): Promise<void> {
  const id =
    body !== null && typeof body === 'object'
      ? (body as { telemetry_user_id?: unknown }).telemetry_user_id
      : undefined;
  return keepServerUserId(serverId, id);
}

/** Forget a server's id, when its session goes. */
export function forgetServerUserId(serverId: string): Promise<void> {
  return update((ids) => {
    delete ids[serverId];
  });
}

/** Forget every server's id, when sharing is turned off. */
export function forgetServerUserIds(): Promise<void> {
  return queue(() => store.delOrThrow('ids'));
}

/** The id an event about `serverId` is sent under, or null when there is none. */
export async function serverUserIdFor(serverId: string): Promise<string | null> {
  await writes.catch(() => undefined);
  return (await store.get('ids'))?.[serverId] ?? null;
}
