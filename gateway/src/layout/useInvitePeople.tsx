import { useCallback, useEffect, useState } from "react";
import type { ReactNode } from "react";
import type { CurrentOrganization } from "@switch-console/switch-client/contracts/workspace";
import { workspaceClient } from "../data/clients";
import { useAuth } from "../data/AuthContext";
import CreateInvitationDialog from "../pages/workspace/CreateInvitationDialog";

export interface InvitePeople {
  /** Whether this person may invite anyone from where they are. */
  canInvite: boolean;
  /** Where the invitation takes people: the workspace, or, where the
   * organization's members come from a directory, the organization. */
  target: string;
  open: () => void;
  /** The invitation dialog, to be rendered by the caller. */
  dialog: ReactNode;
}

/** Inviting people from the workspace the session is in. An admin of the
 * workspace invites to it. Where the organization's members come from a
 * directory, nobody joins one workspace: an org admin invites to the
 * organization through that directory instead, as Organization settings ›
 * Users does, provided the directory takes changes made in Switch. */
export function useInvitePeople(): InvitePeople {
  const { session, capabilities } = useAuth();
  const [isOpen, setOpen] = useState(false);
  const [organization, setOrganization] = useState<CurrentOrganization | null>(null);

  const tenant = session?.tenant ?? null;
  const throughDirectory = capabilities.membersFromDirectory;
  const readsOrganization = throughDirectory && capabilities.administersOrganization;

  useEffect(() => {
    if (!readsOrganization) {
      setOrganization(null);
      return;
    }
    let cancelled = false;
    workspaceClient.currentOrganization().then(
      (row) => {
        if (!cancelled) setOrganization(row);
      },
      (err: unknown) => {
        console.warn("Could not read the organization, so inviting to it is not offered:", err);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [readsOrganization, tenant?.organization_id]);

  const close = useCallback(() => setOpen(false), []);
  const open = useCallback(() => setOpen(true), []);

  if (tenant === null) return { canInvite: false, target: "", open, dialog: null };

  if (throughDirectory) {
    const canInvite =
      organization !== null && organization.administers && organization.directory_takes_changes;
    return {
      canInvite,
      target: organization?.name ?? "",
      open,
      dialog: canInvite && (
        <CreateInvitationDialog
          open={isOpen}
          tenantId={tenant.id}
          fromOrganization={false}
          workspaceName={organization.name}
          emailEnabled
          throughDirectory
          organizationId={organization.id}
          selfId={session?.user.id ?? ""}
          onClose={close}
        />
      ),
    };
  }

  return {
    canInvite: capabilities.administersWorkspace,
    target: tenant.name,
    open,
    dialog: capabilities.administersWorkspace && (
      <CreateInvitationDialog
        open={isOpen}
        tenantId={tenant.id}
        fromOrganization={false}
        workspaceName={tenant.name}
        emailEnabled={session?.invite_email_enabled ?? false}
        onClose={close}
      />
    ),
  };
}
