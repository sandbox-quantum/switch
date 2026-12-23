import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { administersOrganization, administersWorkspace } from '@shared/core/workspaces/workspaces';
import { switchServersStore } from './switch-servers-store';

/**
 * Whether the signed-in account is the operator running `serverId`: what it
 * sets is the whole server's, not one workspace's.
 */
export function operatesServer(serverId: string): boolean {
  return switchServersStore.statusFor(serverId)?.user?.role === 'admin';
}

/**
 * Whether the signed-in account may manage the workspace a view about
 * `serverId` acts in: an admin of that workspace, or the operator
 * running the server, whom the gateway lets administer every workspace.
 */
export function administersWorkspaceInScope(serverId: string): boolean {
  if (operatesServer(serverId)) return true;
  const workspace = workspacesStore.onServerInScope(serverId);
  return workspace !== null && administersWorkspace(workspace);
}

/**
 * Whether the signed-in account passes the server's `require_tenant_admin` in
 * the workspace a view about `serverId` acts in: the operator running the
 * server, an admin of the workspace, or an Org Admin of its organization, who
 * administers every workspace in it with or without a membership there.
 */
export function passesTenantAdminInScope(serverId: string): boolean {
  if (administersWorkspaceInScope(serverId)) return true;
  const workspace = workspacesStore.onServerInScope(serverId);
  return workspace !== null && administersOrganization(workspace);
}

/**
 * Whether the signed-in account may manage the workspace `workspaceId` names:
 * an admin of it, or the operator running its server.
 */
export function administersWorkspaceById(workspaceId: string): boolean {
  const serverId = workspacesStore.serverIdFor(workspaceId);
  if (serverId !== null && operatesServer(serverId)) return true;
  const workspace = workspacesStore.workspaces.find((each) => each.id === workspaceId) ?? null;
  return workspace !== null && administersWorkspace(workspace);
}

/**
 * Whether the signed-in account may connect a messaging app to the workspace
 * `workspaceId` names, and manage the ones connected, as the server's
 * `require_tenant_admin` decides it: the operator running its server, an
 * admin of it, or an Org Admin of its organization, who administers every
 * workspace in it with or without a membership there.
 */
export function mayConnectMessagingApp(workspaceId: string): boolean {
  if (administersWorkspaceById(workspaceId)) return true;
  const workspace = workspacesStore.workspaces.find((each) => each.id === workspaceId) ?? null;
  return workspace !== null && administersOrganization(workspace);
}

/**
 * Whether the signed-in account may invite people to the workspace
 * `workspaceId` names. Where its server keeps organizations in the account
 * every Switch product shares (`inDirectory`), only an Org Admin invites, to
 * the organization, as on the dashboard: nobody there holds a workspace admin
 * role. Elsewhere, its admins and the operator running its server.
 */
export function mayInviteToWorkspace(workspaceId: string, inDirectory: boolean): boolean {
  if (!inDirectory) return administersWorkspaceById(workspaceId);
  const workspace = workspacesStore.workspaces.find((each) => each.id === workspaceId) ?? null;
  return workspace !== null && administersOrganization(workspace);
}
