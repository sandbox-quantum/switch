import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import {
  type OrganizationRole,
  type OwnedBelongings,
  ownedRefusal,
} from "@switch-console/switch-client/contracts/workspace";
import { needsOrganizationSignIn } from "@switch-console/switch-client/contracts/account";
import { organizationToSignInTo, signInAfterAccessEnded } from "../../data/signIn";
import { workspaceClient } from "../../data/clients";
import { signInThenMake, takeKeptChange } from "./afterSignIn";

/** `deleteOwned`: the admin has seen what the person owns and asked for their
 * agents, devices and cloud boxes to be deleted with the removal. */
export type MemberChange =
  | { userId: string; role: OrganizationRole }
  | { userId: string; remove: true; deleteOwned: boolean };
/** A removal refused because the person owns agents, with what they own. */
export type OwnedRemoval = { change: MemberChange & { remove: true }; owned: OwnedBelongings };
const PENDING_CHANGE_KEY = "switch.pendingOrganizationMemberChange";

function make(change: MemberChange): Promise<{ warning: string | null }> {
  return "remove" in change
    ? workspaceClient.removeOrganizationMember(change.userId, change.deleteOwned === true)
    : workspaceClient.updateOrganizationRole(change.userId, change.role);
}

/** Making a change to an organization's members, the way organization Users
 * does: where its members come from a directory that takes the change only
 * with the admin's own sign-in, and theirs has ended or needs doing again,
 * the admin is sent to sign in and the change made again, once, on coming
 * back; a change that already took something away says so first, and
 * offers to finish. `onChanged` runs after each change that went through, and
 * `reload` reads the members again (not after the caller stepped down or
 * left, which takes reading them away). */
export function useMemberChanges({
  organizationId,
  selfId,
  asOperator,
  onChanged,
  reload,
}: {
  organizationId: string;
  selfId: string;
  // The operator is no member there and has nothing to sign in as.
  asOperator: boolean;
  onChanged: () => void;
  reload: () => Promise<void>;
}) {
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionWarning, setActionWarning] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // A change that ended someone's workspace access and then asked for a
  // sign-in, for the admin to finish knowingly, and the WorkOS organization
  // that sign-in is to.
  const [toFinish, setToFinish] = useState<MemberChange | null>(null);
  const [finishSigningInTo, setFinishSigningInTo] = useState<string | null>(null);
  // A removal refused because the person owns agents, for the admin to
  // confirm again knowing what goes with them.
  const [ownedRemoval, setOwnedRemoval] = useState<OwnedRemoval | null>(null);
  const { refresh } = useAuth();

  const act = useCallback(
    async (change: MemberChange, replayed = false) => {
      setBusy(change.userId);
      setActionError(null);
      setActionWarning(null);
      setToFinish(null);
      try {
        // Cleared once the change settles, so the confirmation that asked
        // again stays open, busy, until then.
        const { warning } = await make(change).finally(() => setOwnedRemoval(null));
        setActionWarning(warning);
        onChanged();
        if (change.userId === selfId) {
          // Your own role decides what this page offers you. Stepping down or
          // leaving takes away reading these members at all, and may move the
          // session to another workspace; the page follows it.
          await refresh();
          if ("remove" in change || change.role !== "org_admin") return;
        }
        await reload();
      } catch (err) {
        const owned = "remove" in change && !change.deleteOwned ? ownedRefusal(err) : null;
        if (owned !== null && "remove" in change) {
          setOwnedRemoval({ change, owned });
          return;
        }
        // Once only: a change made again after the sign-in that still asks
        // for one is shown as the failure it is, not sent round again.
        if (needsOrganizationSignIn(err) && !replayed && !asOperator) {
          if (!signInAfterAccessEnded(err)) {
            signInThenMake(PENDING_CHANGE_KEY, change, organizationId, selfId, organizationToSignInTo(err));
            return;
          }
          setToFinish(change);
          setFinishSigningInTo(organizationToSignInTo(err));
        }
        setActionError(err instanceof Error ? err.message : "The change failed");
      } finally {
        setBusy(null);
      }
    },
    [asOperator, onChanged, organizationId, reload, refresh, selfId],
  );

  const replayed = useRef(false);
  useEffect(() => {
    if (replayed.current) return;
    replayed.current = true;
    const pending = takeKeptChange<MemberChange>(PENDING_CHANGE_KEY, organizationId, selfId);
    if (pending !== null) void act(pending, true);
  }, [act, organizationId, selfId]);

  return {
    act,
    busy,
    actionError,
    actionWarning,
    ownedRemoval,
    dismissOwnedRemoval: () => setOwnedRemoval(null),
    toFinish,
    /** Send the admin to sign in, then finish the change on coming back. */
    finish: () =>
      toFinish !== null &&
      signInThenMake(PENDING_CHANGE_KEY, toFinish, organizationId, selfId, finishSigningInTo),
    dismissError: () => {
      setActionError(null);
      setToFinish(null);
    },
    dismissWarning: () => setActionWarning(null),
  };
}
