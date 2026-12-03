import { Button } from '@switch-console/chat-ui/primitives/button';
import { Field, FieldGroup, FieldLabel } from '@switch-console/chat-ui/primitives/field';
import { Input } from '@switch-console/chat-ui/primitives/input';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { createWorkspaceFailureText } from '@renderer/features/workspaces/describe-create-failure';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import { WizardFrame } from '@renderer/lib/ui/wizard-frame';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { LicensePage } from './license-page';
import { onboardingStore } from './onboarding-store';

/**
 * Make the workspace the account will work in.
 *
 * A name and nothing else. The design's address hint under the field describes
 * a workspace reachable at its own subdomain, which is not how a Switch
 * workspace is addressed — it lives on the server you signed in to, and showing
 * an address that resolves to nothing would be the app inventing an answer. The
 * "let my team join automatically" toggle is gone for the same reason: joining
 * by email domain is a thing no Switch server can do yet, so a switch for it
 * would silently do nothing.
 *
 * A server that makes organizations in the account every Switch product shares
 * creates nothing until the account has accepted the current license, so on
 * such a server the license is asked for first, as the dashboard does.
 */
export const CreateWorkspacePage = observer(function CreateWorkspacePage({
  server,
  onBack,
  onCreated,
}: {
  server: SwitchServer;
  /** Null where the account is in no workspace, so there is no list behind this. */
  onBack: (() => void) | null;
  onCreated: () => void;
}) {
  const [name, setName] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /**
   * The workspace the server has already minted, when entering it is what
   * failed.
   *
   * Asking again would offer a name the server has just taken and come back
   * with a conflict that reads as the name being refused. On the page reached
   * with no memberships there is no Back either, so the only remaining move has
   * to be the one that can still work: entering what exists. Kept by the flow
   * rather than this page, so drawing the page again does not lose it.
   */
  const created = onboardingStore.createdOn(server.id);
  const license = useQuery({
    queryKey: ['onboarding-license', server.id],
    queryFn: () => rpc.switchServers.licenseToAccept(server.id),
    enabled: created === null,
  });

  const trimmed = name.trim();
  const ready = created !== null || license.data === null;

  const submit = async () => {
    if (submitting || !ready || (created === null && trimmed === '')) return;
    setSubmitting(true);
    setError(null);
    try {
      const workspace = created ?? (await workspacesStore.create(server.id, trimmed));
      onboardingStore.rememberCreated(workspace);
      await workspacesStore.setActive(workspace.id);
      onboardingStore.rememberCreated(null);
      onCreated();
    } catch (cause) {
      // Two different failures wear the same button. Before the workspace
      // exists the likeliest one is the name, and after it exists the name is
      // settled and what failed was the move into it — saying "could not
      // create" then would be describing the wrong step.
      const opening = onboardingStore.createdOn(server.id);
      setError(
        opening === null
          ? createWorkspaceFailureText(
              cause,
              server.name,
              `${server.name} could not create the workspace.`
            )
          : failureText(cause, `This window could not be moved into ${opening.name}.`)
      );
      setSubmitting(false);
      // Asked for before the license was, or since it changed: the license is
      // what to show, and the server's sentence stays only if it asks for none.
      if (opening === null && isLicenseFirst(cause)) await license.refetch();
    }
  };

  if (created === null && license.data) {
    return (
      <LicensePage
        server={server}
        license={license.data}
        onBack={onBack}
        recheck={async () => {
          setError(null);
          await license.refetch();
        }}
      />
    );
  }

  return (
    <WizardFrame
      title="Create your workspace"
      subtitle={
        onBack === null
          ? `You’re not in a workspace on ${server.name} yet, so you’re the first one here. A workspace is where your agents, rooms and teammates live.`
          : 'A workspace is where your agents, rooms and teammates live.'
      }
      pager={{
        pageName: 'Create your workspace',
        onBack: onBack && !submitting && created === null ? onBack : null,
        onNext: null,
      }}
      footer={
        <>
          {onBack && created === null && (
            <Button variant="outline" onClick={onBack} disabled={submitting}>
              Back
            </Button>
          )}
          <ConfirmButton
            onClick={() => void submit()}
            disabled={submitting || !ready || (created === null && trimmed === '')}
          >
            {created !== null
              ? submitting
                ? 'Opening…'
                : 'Open workspace'
              : submitting
                ? 'Creating…'
                : 'Create workspace'}
          </ConfirmButton>
        </>
      }
    >
      {created === null && license.isPending ? (
        <p className="flex items-center gap-2 text-sm text-foreground-muted">
          <Spinner className="size-3.5" />
          Checking what {server.name} needs first…
        </p>
      ) : created === null && license.isError ? (
        <div className="flex flex-col items-start gap-3">
          <p className="text-sm text-destructive">
            {failureText(
              license.error,
              `Could not ask ${server.name} whether its license has to be accepted first.`
            )}
          </p>
          <Button variant="outline" size="sm" onClick={() => void license.refetch()}>
            Retry
          </Button>
        </div>
      ) : (
        <FieldGroup>
          <Field>
            <FieldLabel htmlFor="create-workspace-name">Name</FieldLabel>
            <Input
              id="create-workspace-name"
              value={name || created?.name || ''}
              onChange={(e) => setName(e.target.value)}
              placeholder="Acme Robotics"
              autoFocus
              disabled={created !== null}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void submit();
              }}
            />
            {error && <p className="mt-1 text-xs text-destructive">{error}</p>}
            {created !== null && (
              <p className="mt-1 text-xs text-foreground-muted">
                {created.name} was created on {server.name}, but this window could not be moved into
                it. Try again — asking for it a second time would only be refused for the name it
                already has.
              </p>
            )}
          </Field>
        </FieldGroup>
      )}
    </WizardFrame>
  );
});

/** The server's refusal to create an organization before its license is accepted. */
function isLicenseFirst(cause: unknown): boolean {
  return (
    cause instanceof RpcError &&
    cause.code === 'GatewayError' &&
    cause.stringField('code') === 'license_first'
  );
}
