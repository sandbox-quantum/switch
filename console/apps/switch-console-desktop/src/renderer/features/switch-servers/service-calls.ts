import { rpc } from '@renderer/lib/ipc';
import type {
  ConnectLevel,
  ServiceFlow,
  ServiceKeyConnected,
  ServicePaste,
  ServicePasteConnected,
  ServiceSignInStarted,
} from '@shared/core/switch-servers/service-connection';

/**
 * What the connect steps ask Switch, bound to where they act: the server's own
 * workspace for the add-server onboarding, or the workspace a Connectors page
 * shows, so a page for one workspace never connects or disconnects in another.
 */
export type ServiceCalls = {
  /**
   * `choices`: what the person picked before signing in (a vendor's site), or
   * none; `level`: the level they picked, or null for the highest offered.
   */
  startSignIn: (
    service: string,
    choices: Record<string, string>,
    level: ConnectLevel | null
  ) => Promise<ServiceSignInStarted>;
  getSignIn: (service: string, flowId: string) => Promise<ServiceFlow>;
  cancelSignIn: (service: string, flowId: string) => Promise<void>;
  connectWithKey: (service: string, fields: Record<string, string>) => Promise<ServiceKeyConnected>;
  /** Connect a service people sign in to with a token or keys pasted in place of the sign-in. */
  connectWithPaste: (service: string, paste: ServicePaste) => Promise<ServicePasteConnected>;
  disconnect: (service: string) => Promise<{ warning: string | null }>;
};

export function serverServiceCalls(serverId: string): ServiceCalls {
  return {
    startSignIn: (service, choices, level) =>
      rpc.switchServers.startServiceConnection(serverId, service, choices, level),
    getSignIn: (service, flowId) => rpc.switchServers.getServiceFlow(serverId, service, flowId),
    cancelSignIn: (service, flowId) =>
      rpc.switchServers.cancelServiceConnection(serverId, service, flowId),
    connectWithKey: (service, fields) =>
      rpc.switchServers.connectServiceWithKey(serverId, service, fields),
    connectWithPaste: (service, paste) =>
      rpc.switchServers.connectServiceWithPaste(serverId, service, paste),
    disconnect: (service) => rpc.switchServers.disconnectService(serverId, service),
  };
}

export function workspaceServiceCalls(workspaceId: string): ServiceCalls {
  return {
    startSignIn: (service, choices, level) =>
      rpc.workspaces.startServiceConnection({ workspaceId, service, choices, level }),
    getSignIn: (service, flowId) => rpc.workspaces.getServiceFlow({ workspaceId, service, flowId }),
    cancelSignIn: (service, flowId) =>
      rpc.workspaces.cancelServiceConnection({ workspaceId, service, flowId }),
    connectWithKey: (service, fields) =>
      rpc.workspaces.connectServiceWithKey({ workspaceId, service, fields }),
    connectWithPaste: (service, paste) =>
      rpc.workspaces.connectServiceWithPaste({ workspaceId, service, ...paste }),
    disconnect: (service) => rpc.workspaces.disconnectService({ workspaceId, service }),
  };
}
