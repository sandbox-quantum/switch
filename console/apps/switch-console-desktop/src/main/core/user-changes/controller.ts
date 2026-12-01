import { createRPCController } from '@shared/lib/ipc/rpc';
import { userChangesService } from './user-changes';

/** The renderer's door to the change sockets (`user-changes.ts`). */
export const userChangesController = createRPCController({
  /** Returns the kinds the socket pushes if it is already live, else null. */
  watch: async (serverId: string, workspaceId: string | null): Promise<string[] | null> => {
    userChangesService.watch(serverId, workspaceId);
    return userChangesService.liveKinds(serverId, workspaceId);
  },
  unwatch: async (serverId: string, workspaceId: string | null): Promise<void> => {
    userChangesService.unwatch(serverId, workspaceId);
  },
});
