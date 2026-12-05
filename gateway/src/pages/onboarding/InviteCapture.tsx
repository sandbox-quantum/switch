import { useEffect, useRef } from "react";
import { Navigate, useLocation } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { inviteTokenFromHash } from "@switch-console/chat-ui/model/invite-link";
import { storePendingInvite } from "../../data/sessionState";
import { reportDone } from "../../telemetry/onboarding";

/** `/invite#token=…`: keep the token for this tab and carry on. Signed out,
 * that is the login page, and the token waits through sign-in (including an
 * identity-provider round trip, which is why it is not kept in memory). */
export default function InviteCapture() {
  const { hash } = useLocation();
  const { refresh } = useAuth();
  const token = inviteTokenFromHash(hash);
  const reported = useRef(false);

  useEffect(() => {
    if (token) {
      if (!reported.current) reportDone("invite_link_entered");
      reported.current = true;
      storePendingInvite(token);
      void refresh();
    }
  }, [token, refresh]);

  return <Navigate to="/" replace />;
}
