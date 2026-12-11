import { useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';
import { rpc } from '@renderer/lib/ipc';
import { log } from '@renderer/utils/logger';
import { wakeDue, wakeEnded, wakeKey } from './cloud-rest';
import { CLOUD_MACHINES_KEY } from './use-cloud-agents';

/**
 * The signs that the person is at the app: its window took focus or came into
 * view, or they clicked or typed in it. A window left open with nobody at it
 * gives none, so it never keeps a machine awake.
 */
const SIGNS_OF_THE_PERSON = ['focus', 'pointerdown', 'keydown'] as const;

/**
 * Tell the server the person is here, when the app opens on `serverId` (or
 * on another workspace of it, `workspaceId`: each has a box of its own) and
 * at each sign of them after that, at most once a minute: their sleeping
 * cloud machine wakes, and an awake one is kept from sleeping. The machine
 * list is read again at once, so the sidebar says it is waking without
 * waiting for its next poll. Mounted for the whole app, so it holds whichever
 * sidebar tab or view is showing.
 */
export function useWakeOnReturn(serverId: string | null, workspaceId: string | null) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (serverId === null) return;
    const key = wakeKey(serverId, workspaceId);
    const wake = () => {
      const now = Date.now();
      if (document.visibilityState === 'hidden' || !wakeDue(key, now)) return;
      void rpc.switchServers
        .wakeCloudMachine(serverId)
        .then((machine) => {
          if (machine === null) wakeEnded(key, now, 'none');
          return queryClient.invalidateQueries({ queryKey: [CLOUD_MACHINES_KEY, serverId] });
        })
        .catch((error: unknown) => {
          // Things are as they were; the next sign of the person tries again
          // soon, and a message still wakes the machine.
          wakeEnded(key, now, 'failed');
          log.warn('Switch Cloud could not be woken:', error);
        });
    };
    wake();
    for (const sign of SIGNS_OF_THE_PERSON) {
      window.addEventListener(sign, wake, { capture: true, passive: true });
    }
    document.addEventListener('visibilitychange', wake);
    return () => {
      for (const sign of SIGNS_OF_THE_PERSON) {
        window.removeEventListener(sign, wake, { capture: true });
      }
      document.removeEventListener('visibilitychange', wake);
    };
  }, [serverId, workspaceId, queryClient]);
}
