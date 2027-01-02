import type {
  HostControllerOverview,
  HostControllerSetupOffer,
} from '@shared/core/host-controllers/host-controllers';
import { createRPCController } from '@shared/lib/ipc/rpc';
import { hostControllerService } from './host-controllers';

/** An SSH host as a machine for a Switch server: its agent controller, and the agents moved onto it. */
export const hostControllersController = createRPCController({
  getOverview: (params: {
    sshHost: string;
    serverId: string;
    workspaceId: string | null;
  }): Promise<HostControllerOverview> =>
    hostControllerService.overview(params.sshHost, params.serverId, params.workspaceId),

  /** What setting up an SSH host offers: the server's release for the standard install, and whether this is a development build. */
  setupOffer: (params: { workspaceId: string }): Promise<HostControllerSetupOffer> =>
    hostControllerService.setupOffer(params.workspaceId),

  /**
   * `useConsoleController`: this Console's own controller (true) or the
   * standard one (false); absent when the person wasn't asked, which a
   * development build of Console takes as its own.
   */
  enable: (params: {
    sshHost: string;
    serverId: string;
    workspaceId: string;
    useConsoleController?: boolean;
  }): Promise<void> =>
    hostControllerService.enable(
      params.sshHost,
      params.serverId,
      params.workspaceId,
      typeof params.useConsoleController === 'boolean'
        ? { useConsoleController: params.useConsoleController }
        : {}
    ),

  restart: (params: { sshHost: string; serverId: string }): Promise<void> =>
    hostControllerService.restart(params.sshHost, params.serverId),

  /** Enrolls the host again when the server no longer knows the machine it was. */
  enrollAgain: (params: { sshHost: string; serverId: string }): Promise<void> =>
    hostControllerService.enrollAgain(params.sshHost, params.serverId),

  /** Turns off this Console's own controller left on a host beside its standard one. */
  removeLeftover: (params: { sshHost: string; serverId: string }): Promise<void> =>
    hostControllerService.removeLeftover(params.sshHost, params.serverId),

  disable: (params: { sshHost: string; serverId: string }): Promise<void> =>
    hostControllerService.disable(params.sshHost, params.serverId, { force: false }),
});
