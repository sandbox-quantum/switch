import { useEffect } from "react";
import { Navigate, useLocation } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { inviteTokenFromHash } from "@switch-console/chat-ui/model/invite-link";
import { storePendingEmailConfirmation } from "../../data/sessionState";

/** `/confirm-email#token=…`: keep the token for this tab and carry on, as
 * `InviteCapture` does. Signed out, that is the login page, and the token
 * waits through sign-in to the account it confirms. */
export default function ConfirmEmailCapture() {
  const { hash } = useLocation();
  const { refresh } = useAuth();
  const token = inviteTokenFromHash(hash);

  useEffect(() => {
    if (token) {
      storePendingEmailConfirmation(token);
      void refresh();
    }
  }, [token, refresh]);

  return <Navigate to="/" replace />;
}
