import {
  FIRST_RUN_OUTLINE_BUTTON,
  OrDivider,
  SignUpSteps,
} from '@switch-console/chat-ui/components/first-run';
import { JoinWithInvite } from '@switch-console/chat-ui/components/join-with-invite';
import { OrganizationSetupForm } from '@switch-console/chat-ui/components/organization-setup-form';
import { greeting } from '@switch-console/chat-ui/model/first-run';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import { ArrowLeft } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { type ReactNode, useState } from 'react';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { createWorkspaceFailureText } from '@renderer/features/workspaces/describe-create-failure';
import {
  workspaceCreationKey,
  workspacesStore,
} from '@renderer/features/workspaces/workspaces-store';
import { DescribedFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type { Workspace } from '@shared/core/workspaces/workspaces';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { enterFirstRunWorkspace } from './enter-workspace';
import { FirstRunFrame } from './first-run-frame';
import { onboardingStore } from './onboarding-store';
import { onboardingStepTelemetry } from './onboarding-telemetry';
import { OrganizationsWithoutWorkspace } from './organizations-without-workspace';
import { useLicenseAcceptedHere } from './server-steps';
import { signInAgain } from './sign-in-again';

const CREATE_OR_JOIN =
  'Create a new organization for your team, or join one you’ve been invited to.';
/** Where organizations are kept in that shared account, people join one through its own invitation email. */
const CREATE = 'Create a new organization for your team.';

/** How far the forms slide sideways as one takes over from the other. */
const SLIDE_PX = 24;
const SLIDE = {
  enter: (direction: number) => ({ opacity: 0, x: direction * SLIDE_PX }),
  center: { opacity: 1, x: 0 },
  exit: (direction: number) => ({ opacity: 0, x: -direction * SLIDE_PX }),
};

/**
 * Set up the organization the account will work in, as the dashboard's
 * sign-up does: its name, under the rules of the account every Switch product
 * shares (the shared form checks them as it is typed), or joining one with an
 * invite link instead, one form at a time. Where organizations live in that
 * account, people join one through its own invitation email, so no invite
 * link is offered there. Creating it makes the organization and its first
 * workspace of the same name, which the window then moves into.
 *
 * Creating can take the server up to a minute and a half where organizations
 * live in that account, and it can ask the person to sign in again first: the
 * form offers that, through this app's browser sign-in, and tries again.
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
  const afterLicense = useLicenseAcceptedHere();
  const user = switchServersStore.statusFor(server.id)?.user ?? null;
  // Held while something is being made or joined: leaving now would land the
  // person two pages on when it resolves.
  const [busy, setBusy] = useState(false);
  /**
   * The workspace the server has already minted, when entering it is what
   * failed.
   *
   * Asking again would offer a name the server has just taken and come back
   * with a refusal that reads as the name being refused, so the only move left
   * is the one that can still work: entering what exists. Kept by the flow
   * rather than this page, so drawing the page again does not lose it.
   */
  const created = onboardingStore.createdOn(server.id);
  // Not while the window is still being moved into it the first time.
  const showCreated = created !== null && !busy;
  const [openError, setOpenError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  // Asked ahead by the workspace picker, under the same key.
  const creation = useQuery({
    queryKey: workspaceCreationKey(server.id, null),
    queryFn: () => rpc.switchServers.workspaceCreation(server.id),
  });
  const inDirectory = creation.data?.organizationsInDirectory === true;

  const enter = async (workspace: Workspace) => {
    try {
      await enterFirstRunWorkspace(server.id, workspace.id);
    } catch (cause) {
      const text = failureText(cause, `This window could not be moved into ${workspace.name}.`);
      setOpenError(text);
      setBusy(false);
      throw new DescribedFailure(cause, text);
    }
    onboardingStore.rememberCreated(null);
    onCreated();
  };

  const openCreated = async (workspace: Workspace) => {
    setOpening(true);
    setOpenError(null);
    try {
      await enter(workspace);
    } catch {
      setOpening(false);
    }
  };

  return (
    <FirstRunFrame
      intro={null}
      step="organization"
      title="Set up your organization"
      lines={[
        afterLicense ? 'Thanks! Now let’s set up your organization.' : greeting(user?.name),
        inDirectory ? CREATE : CREATE_OR_JOIN,
      ]}
      actions={
        onBack && !showCreated ? (
          <Button variant="outline" onClick={onBack} disabled={busy}>
            Back
          </Button>
        ) : null
      }
    >
      {afterLicense && <SignUpSteps active={2} />}
      {showCreated ? (
        <div className="flex flex-col gap-4">
          <h2 className="text-xl font-semibold tracking-tight">Set up your organization</h2>
          <p className="text-sm text-foreground-muted">
            {created.name} was created on {server.name}, but this window could not be moved into it.
            Try again — asking for it a second time would only be refused for the name it already
            has.
          </p>
          {openError && (
            <p role="alert" className="text-sm text-destructive">
              {openError}
            </p>
          )}
          <Button disabled={opening} onClick={() => void openCreated(created)}>
            {opening && <Spinner className="size-3.5" />}
            Open workspace
          </Button>
        </div>
      ) : (
        <CreateOrJoin
          inDirectory={inDirectory}
          busy={busy}
          create={
            <>
              <h2 className="text-xl font-semibold tracking-tight">Set up your organization</h2>
              <OrganizationsWithoutWorkspace server={server} />
              <OrganizationSetupForm
                createOrganization={async (name) => {
                  setBusy(true);
                  try {
                    onboardingStore.rememberCreated(await workspacesStore.create(server.id, name));
                  } catch (cause) {
                    setBusy(false);
                    if (isDirectorySignInRequired(cause))
                      throw new DescribedFailure(
                        cause,
                        'Sign in again to set up your organization.'
                      );
                    throw new Error(
                      createWorkspaceFailureText(
                        cause,
                        server.name,
                        `${server.name} could not set up the organization.`
                      )
                    );
                  }
                }}
                onCreated={async () => {
                  const workspace = onboardingStore.createdOn(server.id);
                  if (workspace !== null) await enter(workspace);
                }}
                needsSignInAgain={(error) =>
                  error instanceof DescribedFailure && isDirectorySignInRequired(error.failure)
                }
                onSignInAgain={() => signInAgain(server.id)}
                telemetry={onboardingStepTelemetry(server.id)}
              />
            </>
          }
          join={
            <JoinWithInvite
              onJoin={async (token) => {
                setBusy(true);
                try {
                  const workspace = await workspacesStore.acceptInvitation(server.id, token);
                  await enterFirstRunWorkspace(server.id, workspace.id);
                } catch (cause) {
                  setBusy(false);
                  throw new DescribedFailure(cause, `${server.name} didn’t accept that invite.`);
                }
                onCreated();
              }}
              telemetry={onboardingStepTelemetry(server.id)}
            />
          }
        />
      )}
    </FirstRunFrame>
  );
});

/**
 * Creating an organization (`create`) or joining one with an invite link
 * (`join`), one form at a time, each sliding sideways into the other's place.
 * Where organizations live in the shared account (`inDirectory`), only creating.
 */
function CreateOrJoin({
  inDirectory,
  busy,
  create,
  join,
}: {
  inDirectory: boolean;
  /** Something is being made or joined: switching forms now would hide it. */
  busy: boolean;
  create: ReactNode;
  join: ReactNode;
}) {
  const [joining, setJoining] = useState(false);
  const reduced = useReducedMotion() ?? false;
  if (inDirectory) return <div className="space-y-6">{create}</div>;
  // Towards the invite link is forwards, back to creating is backwards.
  const direction = joining ? 1 : -1;
  return (
    <AnimatePresence mode="wait" initial={false} custom={direction}>
      <motion.div
        key={joining ? 'join' : 'create'}
        className="space-y-6"
        custom={direction}
        variants={reduced ? undefined : SLIDE}
        initial="enter"
        animate="center"
        exit="exit"
        transition={{
          type: 'spring',
          stiffness: 260,
          damping: 30,
          opacity: { duration: 0.18 },
        }}
      >
        {joining ? (
          <>
            {join}
            <button
              type="button"
              disabled={busy}
              className="flex cursor-pointer items-center gap-2 text-sm font-medium text-foreground hover:text-foreground-muted disabled:cursor-default disabled:opacity-60"
              onClick={() => setJoining(false)}
            >
              <ArrowLeft aria-hidden className="size-4" />
              Create organization
            </button>
          </>
        ) : (
          <>
            {create}
            <OrDivider />
            <Button
              variant="outline"
              className={FIRST_RUN_OUTLINE_BUTTON}
              disabled={busy}
              onClick={() => setJoining(true)}
            >
              Join with invite link
            </Button>
          </>
        )}
      </motion.div>
    </AnimatePresence>
  );
}

/** The server's refusal to create an organization until the person signs in again. */
function isDirectorySignInRequired(cause: unknown): boolean {
  return cause instanceof RpcError && cause.code === 'DirectorySignInRequiredError';
}
