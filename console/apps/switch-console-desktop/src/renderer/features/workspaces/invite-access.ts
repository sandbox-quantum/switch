import {
  serverState,
  type ServerState,
} from '@renderer/features/switch-servers/server-presentation';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { mayInviteToWorkspace } from '@renderer/features/switch-servers/workspace-admin';
import { useOrganizationsInDirectory } from '@renderer/features/workspaces/organizations-in-directory';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import {
  type Workspace,
  type WorkspaceUnavailability,
  workspaceUnavailability,
} from '@shared/core/workspaces/workspaces';

/**
 * What every "invite people" entry point offers for a workspace: the
 * workspace menu's Invite, Home's Invite members, and the top bar's button.
 *
 * - `allowed` — the invitation dialog opens.
 * - `not-allowed` — shown greyed out, with `reason` on hover: the gateway
 *   refuses invitations from anyone but an admin, so the button says who to
 *   ask rather than ending in an error.
 * - `hidden` — nothing to offer: the server is stopped, signed out or not
 *   answering, where its own Start, Sign in and Retry are already on screen;
 *   the workspace cannot be opened, or is not matched to the server's yet, so
 *   the account's role in it is not known; or the server runs on this
 *   computer, where nobody else could follow an invitation.
 */
export type InviteAccess =
  | { kind: 'allowed' }
  | { kind: 'not-allowed'; reason: string }
  | { kind: 'hidden' };

export const WORKSPACE_ADMINS_ONLY =
  'Only workspace admins can invite people. Ask one to invite them.';
export const ORGANIZATION_ADMINS_ONLY =
  'Only organization admins can invite people. Ask one to invite them.';

/**
 * {@link InviteAccess} from what the app knows. `connected` alone admits an
 * invitation: `running-local` is a server on this computer, and every other
 * state has no gateway to take one.
 */
export function inviteAccess(facts: {
  serverState: ServerState;
  unavailable: WorkspaceUnavailability | null;
  /** Matched to a workspace on the server, so the account's role in it is known. */
  matched: boolean;
  mayInvite: boolean;
  /** Its server keeps organizations in the account every Switch product shares. */
  inDirectory: boolean;
}): InviteAccess {
  if (facts.serverState !== 'connected' || facts.unavailable !== null || !facts.matched) {
    return { kind: 'hidden' };
  }
  if (facts.mayInvite) return { kind: 'allowed' };
  return {
    kind: 'not-allowed',
    reason: facts.inDirectory ? ORGANIZATION_ADMINS_ONLY : WORKSPACE_ADMINS_ONLY,
  };
}

/** {@link InviteAccess} for `workspace`, read from the stores. Call from an observer. */
export function inviteAccessFor(workspace: Workspace, inDirectory: boolean): InviteAccess {
  const server = switchServersStore.serverById(workspace.serverId);
  if (server === null) return { kind: 'hidden' };
  return inviteAccess({
    serverState: serverState(server),
    unavailable: workspaceUnavailability(
      workspace,
      workspacesStore.onServer(workspace.serverId).length
    ),
    matched: workspace.tenantId !== null,
    mayInvite: mayInviteToWorkspace(workspace.id, inDirectory),
    inDirectory,
  });
}

/**
 * The invite entry point for `workspace` — null where there is none in scope —
 * as its access and the action that opens the invitation dialog.
 */
export function useWorkspaceInvite(workspace: Workspace | null): {
  access: InviteAccess;
  invite: () => void;
} {
  const showInvitePeopleModal = useShowModal('invitePeopleModal');
  const inDirectory = useOrganizationsInDirectory(workspace?.serverId ?? null);
  if (workspace === null) return { access: { kind: 'hidden' }, invite: () => {} };
  return {
    access: inviteAccessFor(workspace, inDirectory),
    invite: () => showInvitePeopleModal({ workspaceId: workspace.id }),
  };
}
