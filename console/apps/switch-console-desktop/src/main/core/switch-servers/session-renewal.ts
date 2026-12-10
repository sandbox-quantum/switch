import { log } from '@main/lib/logger';
import { fetchMe, GatewayError, renewSession } from './gateway-client';
import { getSessionCookie, listServers } from './servers-store';
import { noteSessionEnded } from './session-ended';
import { SessionRenewalService } from './session-renewal-service';

export const sessionRenewal = new SessionRenewalService({
  listServers,
  readSession: getSessionCookie,
  renew: renewSession,
  probe: async (server) => {
    try {
      await fetchMe(server);
      return 'signed_in';
    } catch (error) {
      if (error instanceof GatewayError && error.kind === 'unauthorized') return 'signed_out';
      if (error instanceof GatewayError && error.kind === 'http') return 'refused';
      return 'unreachable';
    }
  },
  sessionEnded: noteSessionEnded,
  now: () => Date.now(),
  log,
});
