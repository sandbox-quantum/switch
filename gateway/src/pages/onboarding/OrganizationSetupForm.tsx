import "@switch-console/chat-ui/theme.css";
import { OrganizationSetupForm as SharedOrganizationSetupForm } from "@switch-console/chat-ui/components/organization-setup-form";
import { useRef } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { needsOrganizationSignIn } from "@switch-console/switch-client/contracts/account";
import { oidcLoginUrl } from "../../data/signIn";
import { accountClient } from "../../data/clients";
import { ONBOARDING_TELEMETRY } from "../../telemetry/onboarding";

/** Setting up the organization where organizations are kept in the account
 * every Switch product shares: its name, under that account's rules.
 * Creating it there can take up to a minute; the server then switches the
 * session into its one workspace (it re-mints the cookie), so success goes on
 * to `landing`: in the page as it is for someone in no workspace yet, who has
 * nothing loaded that belongs to one, and with a reload for anyone else. */
export default function OrganizationSetupForm({ landing }: { landing: string }) {
  const { session, refresh } = useAuth();
  const navigate = useNavigate();
  // Read before the server switches the session into the new workspace.
  const wasInWorkspace = useRef(false);

  return (
    <SharedOrganizationSetupForm
      createOrganization={async (name) => {
        wasInWorkspace.current = session?.tenant != null;
        await accountClient.createTenant(name);
      }}
      onCreated={async () => {
        if (wasInWorkspace.current) {
          window.location.assign(landing);
          return;
        }
        await refresh();
        navigate(landing, { replace: true });
      }}
      needsSignInAgain={needsOrganizationSignIn}
      onSignInAgain={() => window.location.assign(oidcLoginUrl(null, "/"))}
      telemetry={ONBOARDING_TELEMETRY}
    />
  );
}
