import { type FormEvent, useState } from 'react';
import type { OnboardingTelemetry } from '../model/first-run';
import { normalizedOrgName, orgNameProblem } from '../model/org-name';
import { Alert } from '../primitives/alert';
import { Button } from '../primitives/button';
import { Field } from '../primitives/field';
import { Input } from '../primitives/input';
import { Label } from '../primitives/label';
import { Spinner } from '../primitives/spinner';
import { FIRST_RUN_PRIMARY_BUTTON } from './first-run';

export type OrganizationSetupFormProps = {
  /** Creates the organization named `name` (already normalized and checked).
   * It can take up to a minute; the form says so while it waits. */
  createOrganization: (name: string) => Promise<void>;
  /** The organization was created: go on into it. A throw is shown like a failed create. */
  onCreated: () => Promise<void> | void;
  /** Whether `error`, thrown by `createOrganization`, asks the person to sign in again first. */
  needsSignInAgain: (error: unknown) => boolean;
  /** The "Sign in again" button the form offers when `needsSignInAgain` says so.
   * An app that signs in without leaving the page resolves true once signed
   * in, and the form creates the organization again under the same name;
   * false (the sign-in did not happen) leaves the refusal on screen, and a
   * throw is shown in its place. */
  onSignInAgain: () => Promise<boolean> | void;
  telemetry: OnboardingTelemetry;
};

/** Setting up the organization where organizations are kept in the account
 * every Switch product shares: its name, under that account's rules
 * (`orgNameProblem`), checked as it is typed and sent normalized. */
export function OrganizationSetupForm({
  createOrganization,
  onCreated,
  needsSignInAgain,
  onSignInAgain,
  telemetry,
}: OrganizationSetupFormProps) {
  const [name, setName] = useState('');
  const [error, setError] = useState<string | null>(null);
  // The account asked for a fresh sign-in before it creates anything.
  const [signInAgain, setSignInAgain] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [signingIn, setSigningIn] = useState(false);
  // Show no problem until the person types a name.
  const problem = name === '' ? null : orgNameProblem(name);

  const create = async () => {
    setSubmitting(true);
    setError(null);
    setSignInAgain(false);
    try {
      await createOrganization(normalizedOrgName(name));
      telemetry.done('workspace_created');
      await onCreated();
    } catch (err) {
      telemetry.failed('workspace_created', err);
      setSignInAgain(needsSignInAgain(err));
      setError(err instanceof Error ? err.message : 'Could not set up the organization');
      setSubmitting(false);
    }
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    void create();
  };

  const signInThenRetry = async () => {
    setSigningIn(true);
    try {
      if ((await onSignInAgain()) === true) await create();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSigningIn(false);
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
                disabled={signingIn || submitting}
                onClick={() => void signInThenRetry()}
              >
                {signingIn && <Spinner className="size-3.5" />}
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
          disabled={submitting || signingIn}
          required
          autoFocus
        />
        <p
          id="org-name-help"
          className={`mt-1 text-xs ${problem !== null ? 'text-destructive' : 'text-foreground-muted'}`}
        >
          {problem ?? 'You can change it later.'}
        </p>
      </Field>
      <Button
        type="submit"
        className={FIRST_RUN_PRIMARY_BUTTON}
        disabled={submitting || signingIn || name === '' || problem !== null}
      >
        {submitting && <Spinner className="size-4" />}
        Create organization
      </Button>
      {submitting && (
        <p role="status" className="text-sm text-foreground-muted">
          Setting up your organization. This can take up to a minute.
        </p>
      )}
    </form>
  );
}
