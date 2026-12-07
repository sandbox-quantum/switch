import { useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';
import { rpc } from '@renderer/lib/ipc';
import { wakeDue } from './cloud-rest';
import { CLOUD_MACHINES_KEY } from './use-cloud-agents';

/**
 * Tell the server the person is back, when the app opens on `serverId` and
 * each time its window takes focus or comes into view: their sleeping cloud
 * machine wakes, and an awake one is kept from sleeping. The machine list is
 * read again at once, so the sidebar says it is waking without waiting for
 * its next poll.
 */
export function useWakeOnReturn(serverId: string | null) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (serverId === null) return;
    const wake = () => {
      if (document.visibilityState === 'hidden' || !wakeDue(serverId, Date.now())) return;
      void rpc.switchServers
        .wakeCloudMachine(serverId)
        .then(() => queryClient.invalidateQueries({ queryKey: [CLOUD_MACHINES_KEY, serverId] }))
        .catch(() => {
          // A failed wake leaves things as they were; a message still wakes the machine.
        });
    };
    wake();
    window.addEventListener('focus', wake);
    document.addEventListener('visibilitychange', wake);
    return () => {
      window.removeEventListener('focus', wake);
      document.removeEventListener('visibilitychange', wake);
    };
  }, [serverId, queryClient]);
}
