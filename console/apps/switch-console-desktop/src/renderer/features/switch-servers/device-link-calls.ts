import type { DeviceLinkHost } from '@switch-console/chat-ui/components/link-device-panel';
import { rpc } from '@renderer/lib/ipc';

/** Linking a phone as a device, reaching the server through Console's IPC for `workspaceId`. */
export function linkCalls(
  workspaceId: string
): Pick<DeviceLinkHost, 'beginLink' | 'readLink' | 'cancelLink'> {
  return {
    beginLink: (platform, ownDaemon) =>
      rpc.workspaces.beginMessagingAppLink({ workspaceId, platform, ownDaemon }),
    readLink: (platform, linkId) =>
      rpc.workspaces.readMessagingAppLink({ workspaceId, platform, linkId }),
    cancelLink: (platform, linkId) =>
      rpc.workspaces.cancelMessagingAppLink({ workspaceId, platform, linkId }),
  };
}
