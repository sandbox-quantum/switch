import type { TelemetryServerKind } from '@main/core/telemetry/events';
import { log } from '@main/lib/logger';
import { getServer, serverKindOf } from './servers-store';

/**
 * {@link serverKindOf} for a server known by id, for an event that names its
 * server by id: `unknown` for none, one that is gone, or one that cannot be
 * read. Never rejects — a report must not fail over describing its server.
 */
export async function serverKindById(serverId: string | null): Promise<TelemetryServerKind> {
  if (serverId === null) return 'unknown';
  try {
    const server = await getServer(serverId);
    return server ? serverKindOf(server) : 'unknown';
  } catch (error) {
    log.warn('telemetry: could not read which kind of server an event is about', {
      error: String(error),
    });
    return 'unknown';
  }
}
