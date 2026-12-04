import "@switch-console/chat-ui/theme.css";
import { FIRST_RUN_PRIMARY_BUTTON } from "@switch-console/chat-ui/components/first-run";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Field } from "@switch-console/chat-ui/primitives/field";
import { Input } from "@switch-console/chat-ui/primitives/input";
import { Label } from "@switch-console/chat-ui/primitives/label";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useState } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { createTenant } from "../../data/api";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed } from "../../telemetry/onboarding";

export default function CreateWorkspaceForm({
  landing,
  onCancel,
}: {
  landing?: string;
  onCancel?: () => void;
}) {
  const { session, refresh } = useAuth();
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      // Read before the server switches the session into the new workspace.
      const inWorkspace = session?.tenant != null;
      await createTenant(name.trim());
      reportDone("workspace_created");
      if (inWorkspace) {
        // Every page holds data for the workspace it was opened in: reload.
        window.location.assign(landing ?? "/");
        return;
      }
      // Someone in no workspace yet has nothing loaded for one: read the
      // session again in place.
      await refresh();
      navigate(landing ?? "/", { replace: true });
    } catch (err) {
      reportFailed("workspace_created", failureReason(err));
      setError(err instanceof Error ? err.message : "Could not create the organization");
      setSubmitting(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-4">
      {error && <Alert variant="destructive">{error}</Alert>}
      <Field>
        <Label htmlFor="org-name">Organization name</Label>
        <Input
          id="org-name"
          className="h-10 bg-white"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. your company or team"
          required
          autoFocus
        />
        <p className="mt-1 text-xs text-muted-foreground">
          It starts with one workspace of the same name.
        </p>
      </Field>
      <div className="flex gap-2">
        <Button
          type="submit"
          className={`${FIRST_RUN_PRIMARY_BUTTON} flex-1`}
          disabled={submitting || name.trim() === ""}
        >
          {submitting && <Spinner className="size-4" />}
          Create organization
        </Button>
        {onCancel && (
          <Button variant="outline" onClick={onCancel} disabled={submitting}>
            Cancel
          </Button>
        )}
      </div>
    </form>
  );
}
