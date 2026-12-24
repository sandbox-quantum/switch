import { OrDivider } from '@switch-console/chat-ui/components/first-run';
import { JoinWithInvite } from '@switch-console/chat-ui/components/join-with-invite';
import {
  invitationSummary,
  joinableSummary,
  listedInvitations,
  listedJoinable,
  pickSubtitle,
} from '@switch-console/chat-ui/model/workspace-offers';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { type QueryClient, useQuery } from '@tanstack/react-query';
import { Plus } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  ConfirmEmailNotice,
  emailUnverifiedMessage,
  InvitedBadge,
  joinableWorkspacesKey,
  pendingInvitationsKey,
  useJoinableWorkspaces,
  usePendingInvitations,
} from '@renderer/features/workspaces/pending-invitations';
import {
  workspaceCreationKey,
  workspacesStore,
} from '@renderer/features/workspaces/workspaces-store';
import { DescribedFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { report } from '@renderer/lib/telemetry/report';
import { WizardFrame } from '@renderer/lib/ui/wizard-frame';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type { JoinableWorkspace, PendingInvitation } from '@shared/core/workspaces/invitations';
import type { Workspace } from '@shared/core/workspaces/workspaces';
import { enterFirstRunWorkspace } from './enter-workspace';
import { FirstRunWaiting } from './first-run-frame';
import { onboardingStore } from './onboarding-store';
import { onboardingStepTelemetry, reportOnboardingAction } from './onboarding-telemetry';
import { OrganizationsWithoutWorkspace } from './organizations-without-workspace';
import { signInAgain } from './sign-in-again';

function workspacesQuery(serverId: string) {
  return {
    queryKey: ['onboarding-workspaces', serverId],
    queryFn: () => rpc.switchServers.resolveWorkspaces(serverId),
  };
}

function workspaceCreationQuery(serverId: string) {
  return {
    queryKey: workspaceCreationKey(serverId, null),
    queryFn: () => rpc.switchServers.workspaceCreation(serverId),
  };
}

/**
 * Asks the server ahead what the workspace picker asks it, under the same
 * keys, so the picker opens on its answers: the page in front of it (the
 * license) stays up meanwhile, rather than the picker drawing its own
 * "checking" page for a moment before it goes on by itself.
 */
export async function prefetchWorkspaceChoices(client: QueryClient, serverId: string) {
  await Promise.all([
    client.prefetchQuery(workspacesQuery(serverId)),
    client.prefetchQuery({
      queryKey: pendingInvitationsKey(serverId),
      queryFn: () => rpc.switchServers.listPendingInvitations(serverId),
    }),
    client.prefetchQuery({
      queryKey: joinableWorkspacesKey(serverId),
      queryFn: () => rpc.switchServers.listJoinableWorkspaces(serverId),
    }),
    client.prefetchQuery(workspaceCreationQuery(serverId)),
  ]);
}

/**
 * What the picker does with the server's answers: wait for them, go on by
 * itself (to the form when there is nothing to choose, into the one
 * workspace there is), or show the choice. A failed check, an address not
 * confirmed, or an offer to join is shown, never chosen past.
 */
type PickDecision = 'wait' | 'create' | 'open' | 'show';

const NO_OFFERS: JoinableWorkspace[] = [];

/**
 * Which of the server's workspaces the window should be scoped to.
 *
 * The page asks the server rather than reading the list this app already holds:
 * signing in is the first moment the gateway will say what the account is a
 * member of, and an install that has been sitting on the sign-in form is
 * answering from before that.
 *
 * Memberships are offered, and so are invitations addressed to the account's
 * own address, which it accepts here without a link. A server older than the
 * route that lists those leaves the section out rather than showing it empty:
 * it cannot say whether anyone invited you, and an empty "nobody has" would be
 * a claim it never made. The third kind of row, workspaces open to the domain
 * of the account's address, is joined the same way and left out on the same
 * terms.
 *
 * Setting up an organization is offered unless the server says the account
 * may not, as the workspace switcher does: someone who already created their
 * organization joins others by invitation. Where the server cannot say, or
 * the account is in an organization it does not follow, the page says so,
 * with a fresh sign-in for the second. The organizations the account is still
 * in without a workspace are listed too, each with Leave, as the dashboard's
 * organization step lists them.
 */
export const PickWorkspacePage = observer(function PickWorkspacePage({
  server,
  onBack,
  onPicked,
  onCreate,
}: {
  server: SwitchServer;
  onBack: () => void;
  onPicked: () => void;
  onCreate: () => void;
}) {
  const [opening, setOpening] = useState<string | null>(null);
  const [openError, setOpenError] = useState<string | null>(null);

  const query = useQuery(workspacesQuery(server.id));
  const workspaces = query.data ?? null;
  const invitationsQuery = usePendingInvitations(server.id);
  const invitations = listedInvitations(invitationsQuery.data);
  const joinableQuery = useJoinableWorkspaces(server.id);
  const creation = useQuery(workspaceCreationQuery(server.id));
  const canCreate = creation.data?.canCreate ?? true;
  // Workspaces open to the account's domain are offered here only to someone
  // with no other way in: in no workspace, and not allowed to set up an
  // organization. Anyone else goes on to their own, or to setting one up, and
  // finds these in the workspace switcher once the app is open.
  const offersDomain = (workspaces?.length ?? 0) === 0 && creation.data?.canCreate === false;
  const joinable = offersDomain ? listedJoinable(joinableQuery.data) : NO_OFFERS;
  const joinableFailed = offersDomain && joinableQuery.isError;
  const unconfirmed = emailUnverifiedMessage(
    invitationsQuery.data,
    offersDomain ? joinableQuery.data : undefined
  );

  const open = useCallback(
    async (workspace: Workspace, automatic: boolean) => {
      const action = automatic ? 'workspace_opened_automatically' : 'workspace_opened';
      setOpening(workspace.id);
      setOpenError(null);
      try {
        await enterFirstRunWorkspace(server.id, workspace.id);
        reportOnboardingAction(action, server.id);
        onPicked();
      } catch (cause) {
        reportOnboardingAction(action, server.id, 'failure');
        setOpenError(failureText(cause, `Could not open ${workspace.name}.`));
        setOpening(null);
      }
    },
    [onPicked, server.id]
  );
  // A list that could not be read, once per failure: the page stops here.
  useEffect(() => {
    if (query.isError) reportOnboardingAction('workspaces_load_failed', server.id, 'failure');
  }, [query.isError, server.id]);

  const accept = useCallback(
    async (invitation: PendingInvitation) => {
      setOpening(invitation.id);
      setOpenError(null);
      try {
        const workspace = await workspacesStore.acceptPendingInvitation(server.id, invitation);
        await enterFirstRunWorkspace(server.id, workspace.id);
        onPicked();
      } catch (cause) {
        setOpenError(failureText(cause, `Could not join ${invitation.workspaceName}.`));
        setOpening(null);
      }
    },
    [server.id, onPicked]
  );

  const join = useCallback(
    async (offer: JoinableWorkspace) => {
      setOpening(offer.tenantId);
      setOpenError(null);
      try {
        const workspace = await workspacesStore.joinByDomain(server.id, offer);
        await enterFirstRunWorkspace(server.id, workspace.id);
        onPicked();
      } catch (cause) {
        setOpenError(failureText(cause, `Could not join ${offer.workspaceName}.`));
        setOpening(null);
      }
    },
    [server.id, onPicked]
  );

  const joinWithInvite = useCallback(
    async (token: string) => {
      setOpening('invite');
      setOpenError(null);
      try {
        const workspace = await workspacesStore.acceptInvitation(server.id, token);
        await enterFirstRunWorkspace(server.id, workspace.id);
      } catch (cause) {
        setOpening(null);
        throw new DescribedFailure(cause, `${server.name} didn’t accept that invite.`);
      }
      onPicked();
    },
    [server.id, server.name, onPicked]
  );

  // Once per answer, not once per render: the callbacks are made fresh by the
  // page above, so without the latch a re-render would re-run the choice that
  // is already under way. Every question has to be answered first — an
  // invitation or an open workspace is a choice, so a lone membership beside
  // one is not the only way forward — and a failed check stops the page here,
  // where it is shown, rather than skipping past it on a guess.
  const settled = useRef(false);
  const offers = invitations.length + joinable.length;
  const offersPending = invitationsQuery.isPending || (offersDomain && joinableQuery.isPending);
  // An address not confirmed yet hides offers that may be there, so the page
  // stops to say so, as it does for a check that failed.
  const offersFailed = invitationsQuery.isError || joinableFailed || unconfirmed !== null;
  // Decided as the page draws, so a page about to go on by itself is never
  // painted as a picker first.
  const decision: PickDecision =
    query.isPending || (workspaces !== null && (offersPending || creation.isPending))
      ? 'wait'
      : workspaces === null || offersFailed || offers > 0
        ? 'show'
        : workspaces.length === 0 && canCreate
          ? 'create'
          : workspaces.length === 1
            ? 'open'
            : 'show';
  // What the page settled on, which later answers (a Retry) do not take back.
  const [settledAs, setSettledAs] = useState<PickDecision | null>(null);
  // Before the next paint, so nothing of the picker is drawn on the way.
  useLayoutEffect(() => {
    if (workspaces === null || decision === 'wait' || settled.current) return;
    settled.current = true;
    setSettledAs(decision);
    onboardingStore.resolved(workspaces, offers);
    if (decision === 'create') {
      reportOnboardingAction('sent_to_create_workspace', server.id);
      onCreate();
      return;
    }
    if (decision === 'open') {
      void open(workspaces[0]!, true);
      return;
    }
    report(
      'onboarding_page',
      {
        page: 'choose_workspace',
        path: onboardingStore.via,
        rehearsal: onboardingStore.rehearsal,
      },
      server.id
    );
  }, [workspaces, offers, decision, open, onCreate, server.id]);

  const [signingIn, setSigningIn] = useState(false);
  const [signInError, setSignInError] = useState<string | null>(null);
  // A fresh sign-in can bring an organization the last one did not, so the
  // page asks every question again and decides again from the answers.
  const signInThenAskAgain = async () => {
    setSigningIn(true);
    setSignInError(null);
    try {
      if (!(await signInAgain(server.id))) return;
      settled.current = false;
      await Promise.all([
        query.refetch(),
        invitationsQuery.refetch(),
        joinableQuery.refetch(),
        creation.refetch(),
      ]);
    } catch (cause) {
      setSignInError(failureText(cause, `Couldn’t sign in to ${server.name} again.`));
    } finally {
      setSigningIn(false);
    }
  };

  // Going on by itself: a spinner and nothing else, until the next page is drawn. A
  // workspace that could not be opened is shown on the picker, with why.
  const going = settledAs ?? decision;
  if (going === 'wait' || going === 'create' || (going === 'open' && openError === null))
    return <FirstRunWaiting />;

  // Rows go by their organization where the server names one: sign-up names
  // an organization and calls its first workspace "Default", which says nothing.
  const byOrganization =
    (workspaces ?? []).some((workspace) => workspace.organizationName !== null) ||
    joinable.some((offer) => offer.organizationName !== null);
  const pageTitle = byOrganization ? 'Choose your organization' : 'Choose your workspace';

  return (
    <WizardFrame
      title={pageTitle}
      subtitle={`${pickSubtitle(workspaces?.length ?? 0, offers)} ${
        byOrganization
          ? 'An organization holds your agents, rooms and templates; nothing in it is visible to other organizations.'
          : 'A workspace holds your agents, rooms and templates; nothing in it is visible to other workspaces.'
      }`}
      /* The chevron below repeats this. It is unlabelled, so it cannot be the
         only way back from a page whose rows all lead forward. Both are held
         shut while a workspace is being opened, since leaving now would land
         the user two pages on when it resolves. */
      footer={
        <Button variant="outline" onClick={onBack} disabled={opening !== null}>
          Back
        </Button>
      }
      pager={{
        pageName: pageTitle,
        onBack: opening === null ? onBack : null,
        onNext: null,
      }}
    >
      {query.isError ? (
        <div className="flex flex-col items-start gap-3">
          <p className="text-sm text-destructive">
            {failureText(query.error, `Could not ask ${server.name} which workspaces you’re in.`)}
          </p>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              reportOnboardingAction('workspaces_retry', server.id);
              void query.refetch();
            }}
          >
            Retry
          </Button>
        </div>
      ) : (
        <div className="flex w-full flex-col gap-3">
          <ul className="flex flex-col gap-2">
            {(workspaces ?? []).map((workspace) => (
              <WorkspaceRow
                key={workspace.id}
                workspace={workspace}
                named={rowNames(
                  workspace.name,
                  workspace.organizationName,
                  (workspaces ?? []).filter(
                    (other) => other.organizationId === workspace.organizationId
                  ).length
                )}
                opening={opening === workspace.id}
                disabled={opening !== null}
                onOpen={() => void open(workspace, false)}
              />
            ))}
            {invitations.map((invitation) => (
              <InvitationRow
                key={invitation.id}
                invitation={invitation}
                accepting={opening === invitation.id}
                disabled={opening !== null}
                onAccept={() => void accept(invitation)}
              />
            ))}
            {joinable.map((offer) => (
              <JoinableRow
                key={offer.tenantId}
                offer={offer}
                named={rowNames(
                  offer.workspaceName,
                  offer.organizationName,
                  joinable.filter((other) => other.organizationName === offer.organizationName)
                    .length
                )}
                joining={opening === offer.tenantId}
                disabled={opening !== null}
                onJoin={() => void join(offer)}
              />
            ))}
          </ul>

          {invitationsQuery.isPending && (
            <p className="flex items-center gap-2 text-xs text-foreground-muted">
              <Spinner className="size-3" />
              Checking for invitations to your address…
            </p>
          )}
          {invitationsQuery.isError && (
            <div className="flex items-center gap-3">
              <p className="min-w-0 flex-1 text-sm text-destructive">
                {failureText(
                  invitationsQuery.error,
                  `Could not ask ${server.name} for invitations to your address.`
                )}
              </p>
              <Button variant="outline" size="sm" onClick={() => void invitationsQuery.refetch()}>
                Retry
              </Button>
            </div>
          )}

          {unconfirmed !== null && (
            <ConfirmEmailNotice serverId={server.id} message={unconfirmed} compact={false} />
          )}

          {joinableFailed && (
            <div className="flex items-center gap-3">
              <p className="min-w-0 flex-1 text-sm text-destructive">
                {failureText(
                  joinableQuery.error,
                  `Could not ask ${server.name} which workspaces are open to your e-mail domain.`
                )}
              </p>
              <Button variant="outline" size="sm" onClick={() => void joinableQuery.refetch()}>
                Retry
              </Button>
            </div>
          )}

          {openError && <p className="text-sm text-destructive">{openError}</p>}

          <OrganizationsWithoutWorkspace server={server} />

          {canCreate ? (
            <>
              <div className="flex items-center gap-3">
                <span className="h-px flex-1 bg-border" />
                <span className="text-xs text-foreground-muted">or</span>
                <span className="h-px flex-1 bg-border" />
              </div>

              <button
                type="button"
                onClick={onCreate}
                disabled={opening !== null}
                className="flex items-center justify-center gap-2 rounded-[10px] border border-dashed border-border px-3.5 py-3 text-sm font-medium text-foreground hover:bg-[var(--sel-soft)] disabled:opacity-50"
              >
                <Plus className="size-4" />
                Set up a new organization
              </button>
            </>
          ) : creation.data?.organizationsUnreadable ? (
            // Not being allowed to create is no answer when the server could
            // not ask which organizations the account is in.
            <div className="flex items-center gap-3">
              <p className="min-w-0 flex-1 text-sm text-destructive">
                {server.name} couldn’t reach your organization’s account to see which organizations
                you’re in.
              </p>
              <Button variant="outline" size="sm" onClick={() => void creation.refetch()}>
                Retry
              </Button>
            </div>
          ) : (
            (workspaces ?? []).length + offers === 0 && (
              <div className="flex flex-col gap-4">
                {creation.data?.inUnfollowedOrganization ? (
                  <div className="flex flex-col items-start gap-3">
                    <p className="text-sm text-foreground-muted">
                      {server.name} couldn’t connect your organization. Sign in again, and if that
                      doesn’t help, contact support.
                    </p>
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={signingIn || opening !== null}
                      onClick={() => void signInThenAskAgain()}
                    >
                      {signingIn && <Spinner className="size-3.5" />}
                      Sign in again
                    </Button>
                    {signInError && <p className="text-sm text-destructive">{signInError}</p>}
                  </div>
                ) : creation.data?.organizationsInDirectory ? (
                  // The dashboard's words there: its invitation email is the way
                  // in, and a fresh sign-in picks up the organization it joined.
                  <div className="flex flex-col items-start gap-3">
                    <p className="text-sm text-foreground-muted">
                      You’re not in an organization yet. Ask an admin of your organization to invite
                      you. If you’ve just been invited or added, sign in again to pick it up.
                    </p>
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={signingIn || opening !== null}
                      onClick={() => void signInThenAskAgain()}
                    >
                      {signingIn && <Spinner className="size-3.5" />}
                      Sign in again
                    </Button>
                    {signInError && <p className="text-sm text-destructive">{signInError}</p>}
                  </div>
                ) : (
                  <p className="text-sm text-foreground-muted">
                    You’re not in a workspace here yet. Ask a workspace admin to invite you.
                  </p>
                )}
                {/* Where organizations live in the shared account, its own invitation email is the way in. */}
                {!creation.data?.organizationsInDirectory && (
                  <>
                    <OrDivider />
                    <JoinWithInvite
                      onJoin={joinWithInvite}
                      telemetry={onboardingStepTelemetry(server.id)}
                    />
                  </>
                )}
              </div>
            )
          )}
        </div>
      )}
    </WizardFrame>
  );
});

/**
 * What a row is called: its organization, with the workspace under it only
 * where the list holds several of that organization's, and the workspace
 * alone where no organization is named.
 */
function rowNames(
  workspaceName: string,
  organizationName: string | null,
  listedOfOrganization: number
): { name: string; workspace: string | null } {
  if (organizationName === null) return { name: workspaceName, workspace: null };
  return {
    name: organizationName,
    workspace: listedOfOrganization > 1 ? workspaceName : null,
  };
}

type RowNames = ReturnType<typeof rowNames>;

function JoinableRow({
  offer,
  named,
  joining,
  disabled,
  onJoin,
}: {
  offer: JoinableWorkspace;
  named: RowNames;
  joining: boolean;
  disabled: boolean;
  onJoin: () => void;
}) {
  return (
    <li>
      <button
        type="button"
        onClick={onJoin}
        disabled={disabled}
        data-testid="joinable-workspace-row"
        className="flex w-full items-center gap-3 rounded-[10px] border border-border bg-[var(--surface-2)] px-3.5 py-3 text-left hover:bg-[var(--sel-soft)] disabled:opacity-60"
      >
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-background-tertiary text-sm font-semibold text-foreground">
          {initialOf(named.name)}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium text-foreground">{named.name}</span>
          <span className="block truncate text-xs text-foreground-muted">
            {named.workspace === null
              ? joinableSummary(offer.domain)
              : `${named.workspace} · ${joinableSummary(offer.domain)}`}
          </span>
        </span>
        {joining ? (
          <Spinner className="size-3.5 shrink-0" />
        ) : (
          <span className={ROW_ACTION}>Join</span>
        )}
      </button>
    </li>
  );
}

function InvitationRow({
  invitation,
  accepting,
  disabled,
  onAccept,
}: {
  invitation: PendingInvitation;
  accepting: boolean;
  disabled: boolean;
  onAccept: () => void;
}) {
  return (
    <li>
      <button
        type="button"
        onClick={onAccept}
        disabled={disabled}
        data-testid="pending-invitation-row"
        className="flex w-full items-center gap-3 rounded-[10px] border border-border bg-[var(--surface-2)] px-3.5 py-3 text-left hover:bg-[var(--sel-soft)] disabled:opacity-60"
      >
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-background-tertiary text-sm font-semibold text-foreground">
          {initialOf(invitation.workspaceName)}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium text-foreground">
            {invitation.workspaceName}
          </span>
          <span className="block truncate text-xs text-foreground-muted">
            {invitationSummary(invitation.invitedBy, invitation.role)}
          </span>
        </span>
        <InvitedBadge />
        {accepting ? (
          <Spinner className="size-3.5 shrink-0" />
        ) : (
          <span className={ROW_ACTION}>Accept</span>
        )}
      </button>
    </li>
  );
}

function WorkspaceRow({
  workspace,
  named,
  opening,
  disabled,
  onOpen,
}: {
  workspace: Workspace;
  named: RowNames;
  opening: boolean;
  disabled: boolean;
  onOpen: () => void;
}) {
  return (
    <li>
      <button
        type="button"
        onClick={onOpen}
        disabled={disabled}
        className="flex w-full items-center gap-3 rounded-[10px] border border-border bg-[var(--surface-2)] px-3.5 py-3 text-left hover:bg-[var(--sel-soft)] disabled:opacity-60"
      >
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-background-tertiary text-sm font-semibold text-foreground">
          {initialOf(named.name)}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium text-foreground">{named.name}</span>
          {named.workspace !== null && (
            <span className="block truncate text-xs text-foreground-muted">{named.workspace}</span>
          )}
        </span>
        {workspace.role && (
          <span className="shrink-0 rounded bg-background-tertiary px-1 py-px text-[10px] font-medium tracking-wide text-foreground-muted uppercase">
            {workspace.role}
          </span>
        )}
        {opening ? (
          <Spinner className="size-3.5 shrink-0" />
        ) : (
          <span className={ROW_ACTION}>Open</span>
        )}
      </button>
    </li>
  );
}

/** A row's action, drawn as the button the whole row is. */
const ROW_ACTION =
  'shrink-0 rounded-md border border-border bg-background px-2.5 py-1 text-xs font-medium text-foreground';

const GRAPHEMES = new Intl.Segmenter();

/** By grapheme, so a name starting with an emoji is not cut in half. */
function initialOf(name: string): string {
  return ([...GRAPHEMES.segment(name)][0]?.segment ?? '?').toUpperCase();
}
