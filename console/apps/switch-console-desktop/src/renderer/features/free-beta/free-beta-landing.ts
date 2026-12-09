import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { knownFeatureFlags, preloadFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { queryClient } from '@renderer/lib/query-client';
import { log } from '@renderer/utils/logger';
import { freeBetaSeenQuery } from './free-beta';

/** How long the landing waits for the server's flags before going on without them. */
const FLAGS_WAIT_MS = 3_000;

/**
 * Reads what decides whether the Free Beta notice opens on landing in the app
 * on `serverId` — its flags, and its marker for the person signed in — while
 * the first run's last screen is still up. The window then lands with the
 * notice already open over the chat, rather than drawing the chat alone for
 * as long as the server takes to answer and opening the notice over it after.
 *
 * Never raises. A marker that could not be read is left for the window to
 * ask again, holding switch-buddy's first messages meanwhile, as it would
 * without this read.
 */
export async function readFreeBetaBeforeLanding(serverId: string): Promise<void> {
  await preloadFeatureFlags([serverId], FLAGS_WAIT_MS);
  const userId = switchServersStore.statusFor(serverId)?.user?.id ?? null;
  if (
    userId === null ||
    !switchServersStore.isConnected(serverId) ||
    knownFeatureFlags(serverId)?.switch_cloud !== true
  )
    return;
  const query = freeBetaSeenQuery(serverId, userId);
  await queryClient.prefetchQuery(query);
  const state = queryClient.getQueryState(query.queryKey);
  if (state?.status !== 'error') return;
  log.warn('free beta: could not ask the server before landing whether it was shown', {
    serverId,
    error: state.error,
  });
  queryClient.removeQueries({ queryKey: query.queryKey, exact: true });
}
