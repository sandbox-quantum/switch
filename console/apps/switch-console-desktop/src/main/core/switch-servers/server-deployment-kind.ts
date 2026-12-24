import { KV } from '@main/db/kv';
import { log } from '@main/lib/logger';
import { normaliseServerUrl } from '@shared/core/switch-servers/switch-servers';
import { asDeploymentKind, type ServerDeploymentKind } from './deployment-kinds';

/**
 * What each server said it is (`./deployment-kinds`, CHOO-4627).
 *
 * Telemetry reads it to tell Switch Cloud from any other server in
 * `server_kind`, which until servers said so was told only by comparing the
 * address with the Cloud this build names — and a build that names none (every
 * stable one) reported Cloud as `external`. Kept per address, since
 * `serverKindOf` also describes an address that never became a server row.
 *
 * Held in memory for the synchronous reads that describe an event, and kept
 * across restarts so an event sent before the server is next asked still
 * knows. A server predating the field says nothing, and its kind is worked out
 * as before.
 */
const store = new KV<{ kinds: Record<string, ServerDeploymentKind> }>('server-deployment-kinds');

const known = new Map<string, ServerDeploymentKind>();

/** Read the kinds kept from earlier runs. Run once at boot. */
export async function loadServerDeploymentKinds(): Promise<void> {
  const kept = (await store.get('kinds')) ?? {};
  for (const [url, kind] of Object.entries(kept)) {
    const valid = asDeploymentKind(kind);
    if (valid) known.set(url, valid);
  }
}

/** What the server at `url` said it is, or null when it has not said. */
export function deploymentKindOf(url: string): ServerDeploymentKind | null {
  return known.get(normaliseServerUrl(url)) ?? null;
}

/** Keep what the server at `url` said it is; null (it said nothing) is ignored. */
export function recordServerDeploymentKind(url: string, kind: ServerDeploymentKind | null): void {
  if (kind === null) return;
  const key = normaliseServerUrl(url);
  if (known.get(key) === kind) return;
  known.set(key, kind);
  void store.setOrThrow('kinds', Object.fromEntries(known)).catch((error: unknown) => {
    log.warn('switch-servers: could not keep which kind of server a server is', {
      error: String(error),
    });
  });
}

/** Forget what the server at `url` said, when it is removed: whatever is at
 * that address next may be another kind of server. */
export function forgetServerDeploymentKind(url: string): void {
  if (!known.delete(normaliseServerUrl(url))) return;
  void store.setOrThrow('kinds', Object.fromEntries(known)).catch((error: unknown) => {
    log.warn('switch-servers: could not forget which kind of server a server was', {
      error: String(error),
    });
  });
}

/** For tests: forget everything this run has learned. */
export function resetServerDeploymentKindsForTest(): void {
  known.clear();
}
