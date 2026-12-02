import "@switch-console/chat-ui/theme.css";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Field } from "@switch-console/chat-ui/primitives/field";
import { Input } from "@switch-console/chat-ui/primitives/input";
import { Label } from "@switch-console/chat-ui/primitives/label";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useState } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import {
  DIRECTORY_ORGANIZATION_NAME_MAX,
  createTenant,
  needsOrganizationSignIn,
  oidcLoginUrl,
} from "../../data/api";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed } from "../../telemetry/onboarding";
import { PRIMARY_BUTTON } from "../auth/AuthLayout";

/** What makes a name the organization's account can't take, as it would
 * say it; null for one it takes. The same rules the account service checks,
 * so a name is refused here rather than after a minute of setting up. */
export function organizationNameProblem(name: string): string | null {
  const trimmed = name.trim();
  if (trimmed === "") return null;
  if ([...trimmed].length > DIRECTORY_ORGANIZATION_NAME_MAX) {
    return `Use ${DIRECTORY_ORGANIZATION_NAME_MAX} characters or fewer.`;
  }
  if (/["\\]/.test(trimmed)) return 'Leave out double quotes (") and backslashes (\\).';
  return null;
}

/** Setting up the organization where organizations are kept in the account
 * every Switch product shares: its name, under that account's rules.
 * Creating it there can take up to a minute; the server then switches the
 * session into its one workspace (it re-mints the cookie), so success goes on
 * to `landing`: in the page as it is for someone in no workspace yet, who has
 * nothing loaded that belongs to one, and with a reload for anyone else. */
export default function OrganizationSetupForm({ landing }: { landing: string }) {
  const { session, refresh } = useAuth();
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  // The account asked for a fresh sign-in before it creates anything.
  const [signInAgain, setSignInAgain] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const problem = organizationNameProblem(name);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    setSignInAgain(false);
    try {
      // Read before the server switches the session into the new workspace.
      const inWorkspace = session?.tenant != null;
      await createTenant(name.trim());
      reportDone("workspace_created");
      if (inWorkspace) {
        window.location.assign(landing);
        return;
      }
      await refresh();
      navigate(landing, { replace: true });
    } catch (err) {
      reportFailed("workspace_created", failureReason(err));
      setSignInAgain(needsOrganizationSignIn(err));
      setError(err instanceof Error ? err.message : "Could not set up the organization");
      setSubmitting(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-4">
      {error && (
        <Alert variant="destructive">
          <div className="space-y-2">
            <p>{error}</p>
            {signInAgain && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => window.location.assign(oidcLoginUrl(null, "/"))}
              >
                Sign in again
              </Button>
            )}
          </div>
        </Alert>
      )}
      <Field>
        <Label htmlFor="org-name">Organization name</Label>
        <Input
          id="org-name"
          className="h-10 bg-white"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. your company or team"
          aria-invalid={problem !== null}
          aria-describedby="org-name-help"
          disabled={submitting}
          required
          autoFocus
        />
        <p
          id="org-name-help"
          className={`mt-1 text-xs ${problem !== null ? "text-destructive" : "text-muted-foreground"}`}
        >
          {problem ?? "You can change it later."}
        </p>
      </Field>
      <Button
        type="submit"
        className={PRIMARY_BUTTON}
        disabled={submitting || name.trim() === "" || problem !== null}
      >
        {submitting && <Spinner className="size-4" />}
        Create organization
      </Button>
      {submitting && (
        <p role="status" className="text-sm text-muted-foreground">
          Setting up your organization. This can take up to a minute.
        </p>
      )}
    </form>
  );
}
