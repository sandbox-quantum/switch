import { observer } from 'mobx-react-lite';
import { Fragment, type ReactNode, useEffect, useState } from 'react';
import { readFreeBetaBeforeLanding } from '@renderer/features/free-beta/free-beta-landing';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents-key';
import { findBuddy } from '@renderer/features/switch-buddy/buddy-identity';
import { BuddyStep } from '@renderer/features/switch-buddy/buddy-step';
import { reportBuddyStep } from '@renderer/features/switch-buddy/buddy-telemetry';
import { openBuddyAfterOnboarding } from '@renderer/features/switch-buddy/open-buddy';
import { ExternalServerStep, SignInStep } from '@renderer/features/switch-servers/AddServerModal';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { useSwitchCloud } from '@renderer/features/switch-servers/use-switch-cloud';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { queryClient } from '@renderer/lib/query-client';
import { report } from '@renderer/lib/telemetry/report';
import { WizardChromeProvider, type WizardExit } from '@renderer/lib/ui/wizard-frame';
import { log } from '@renderer/utils/logger';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import type {
  AddServerChoiceName,
  AddServerStepName,
} from '@shared/core/switch-servers/add-server-steps';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type { RendererTelemetryEvents } from '@shared/core/telemetry/renderer-events';
import { workspaceUnavailability } from '@shared/core/workspaces/workspaces';
import { CreateWorkspacePage } from './create-workspace-page';
import { type CloudChoiceState, HowToRunPage } from './how-to-run-page';
import { LocalSetupProgress } from './local-setup-progress';
import { OnboardingIntro } from './onboarding-intro';
import { onboardingStore, type OnboardingPage } from './onboarding-store';
import { reportOnboardingAction } from './onboarding-telemetry';
import { PickWorkspacePage } from './pick-workspace-page';
import { ServerSteps } from './server-steps';
import { WelcomePage } from './welcome-page';

/**
 * The first-run pages and the add-server wizard's steps, named against each
 * other so both funnels answer the same question.
 *
 * The pages that set a server up are the wizard's own steps drawn full window,
 * so reporting them under new names would split "how far did people get" in
 * two. `firstRun` on the event is what keeps them apart where it matters. The
 * welcome, workspace and buddy pages belong to no step of the wizard and are
 * not reported here.
 */
const STEP_FOR_PAGE: Record<OnboardingPage, AddServerStepName | null> = {
  welcome: null,
  howToRun: 'choose',
  local: 'local',
  connect: 'external',
  signIn: 'signIn',
  pickWorkspace: null,
  createWorkspace: null,
  meetBuddy: null,
};

/**
 * Which path each page belongs to. Whether a server signed in to was typed in,
 * was Switch Cloud or was started here is the one thing the table cannot know,
 * so `choiceForPage` refines it.
 */
const CHOICE_FOR_PAGE: Record<OnboardingPage, AddServerChoiceName> = {
  welcome: 'none',
  howToRun: 'none',
  local: 'local',
  connect: 'external',
  signIn: 'external',
  pickWorkspace: 'external',
  createWorkspace: 'external',
  meetBuddy: 'external',
};

/**
 * Everything the window shows before there is a workspace to show: what
 * Switch is, where it runs, signing in, the workspace, and meeting
 * switch-buddy, the first agent, which the flow ends in a chat with.
 *
 * The pages that set the server up are the add-server wizard's own steps,
 * drawn full window instead of in a dialog, so the Docker check, the
 * connection form and the sign-in cannot drift from what the rest of the app
 * does.
 */
/** Each page as the first-run funnel names it. */
const FUNNEL_PAGE: Record<OnboardingPage, RendererTelemetryEvents['onboarding_page']['page']> = {
  welcome: 'welcome',
  howToRun: 'how_to_run',
  local: 'local_setup',
  connect: 'server_address',
  signIn: 'sign_in',
  pickWorkspace: 'choose_workspace',
  createWorkspace: 'create_workspace',
  meetBuddy: 'meet_buddy',
};

/** What ended the first run, for the funnel's last step. */
type FinishAction = Extract<
  RendererTelemetryEvents['onboarding_action']['action'],
  'finished' | 'finish_later' | 'back_to_app' | 'finished_buddy_not_offered'
>;

/** How the install runs Switch, once the page on screen says. */
function funnelPath(page: OnboardingPage): RendererTelemetryEvents['onboarding_page']['path'] {
  if (page === 'welcome' || page === 'howToRun') return 'none';
  if (page === 'local') return 'local';
  if (page === 'connect') return 'external';
  return onboardingStore.via;
}

export const OnboardingFlow = observer(function OnboardingFlow() {
  const { navigate } = useNavigate();
  const page = onboardingStore.page;
  // A first run picked up at launch whose server has been removed since has
  // nothing left to set up: it ends, rather than drawing the address form a
  // flow falls back to when its server goes from under it.
  const lost =
    onboardingStore.resumed &&
    onboardingStore.serverId !== null &&
    switchServersStore.serverById(onboardingStore.serverId) === null;
  useEffect(() => {
    if (!lost) return;
    log.info('onboarding: the server a resumed first run was setting up is gone; ending it');
    onboardingStore.reset();
  }, [lost]);
  // switch-buddy runs on this computer at the end unless the server offers
  // the person a Switch Cloud box, and even then they can choose this
  // computer: its providers are checked now, while the person signs in, so
  // the buddy's page knows what is signed in here by the time it opens.
  useEffect(() => {
    void rpc.embeddedController.precheckProviders();
  }, []);
  // Every page as it opens, so the last one an install reports is where it
  // stopped.
  const introPending = onboardingStore.introPending;
  useEffect(() => {
    // The workspace picker says so itself: it often moves straight on, and a
    // page the person never saw must not count as reached. Meet switch-buddy
    // says so once the steps the server asks in front of it are done.
    if (page === 'pickWorkspace' || page === 'meetBuddy' || lost) return;
    // Welcome is behind the intro while it plays, and is reached when it ends.
    if (page === 'welcome' && introPending) return;
    report(
      'onboarding_page',
      { page: FUNNEL_PAGE[page], path: funnelPath(page), rehearsal: onboardingStore.rehearsal },
      onboardingStore.serverId
    );
  }, [page, introPending, lost]);

  const goTo = (page: OnboardingPage) => {
    onboardingStore.goTo(page);
    reportPage(page);
  };

  /**
   * Leave a Cloud onboarding opened from the app, for the workspace it was
   * opened from: the Cloud's entry stays, and the switcher offers it again.
   */
  const backToApp = () => {
    const returnTo = onboardingStore.fromApp?.workspaceId ?? null;
    reportOnboardingAction('back_to_app', onboardingStore.serverId);
    if (returnTo === null) {
      onboardingStore.reset();
      return;
    }
    // Back in that workspace before the flow ends, so the Cloud's is not drawn
    // for the moment in between.
    const serverId = workspacesStore.serverIdFor(returnTo);
    workspacesStore.setActive(returnTo).then(
      () => {
        if (serverId !== null) navigate('server', { serverId });
        onboardingStore.reset();
      },
      (cause: unknown) => {
        log.warn('onboarding: could not go back to the workspace the Cloud onboarding left', {
          error: cause,
        });
        onboardingStore.reset();
      }
    );
  };

  /** Back one page, as every page's Back goes: the flow decides where that is, not the page. */
  const back = () => {
    // Opened from the app, the first page leads back to it.
    if (onboardingStore.previousPage === null && onboardingStore.fromApp !== null) {
      backToApp();
      return;
    }
    const from = onboardingStore.page;
    const to = onboardingStore.back();
    if (to !== from) reportPage(to);
  };

  /**
   * Leave the first-run pages for the app, on the server they set up. `how`
   * is what ended the flow, for the funnel's last step.
   */
  const finish = (serverId: string | null, how: FinishAction = 'finished') => {
    reportOnboardingAction(how, serverId);
    onboardingStore.reset();
    if (serverId === null) return;
    void switchServersStore.setActive(serverId);
    navigate('server', { serverId });
  };

  /**
   * Leave them for Home on `serverId`, where the flow ends by itself with
   * nothing on screen but the backdrop: the Free Beta notice that may open
   * over Home is decided first, as for the buddy's chat, so it does not open
   * a moment after Home is drawn.
   */
  const finishOnHome = async (
    serverId: string,
    how: Extract<FinishAction, 'finished' | 'finished_buddy_not_offered'>
  ) => {
    reportOnboardingAction(how, serverId);
    await switchServersStore.setActive(serverId);
    await readFreeBetaBeforeLanding(serverId);
    navigate('server', { serverId });
    onboardingStore.reset();
  };

  /** Leave them for the buddy's chat: its own once it exists, else the one waiting for a provider. */
  const finishWithBuddy = async (
    serverId: string,
    agent: { agentId: string; name: string } | null
  ) => {
    // The destination is chosen, its chat found or made, and what it draws
    // first read (the Free Beta notice that may open over it, the agents list
    // it finds the buddy in) while the flow is still on screen: ending the
    // flow first would draw the app's home page, or the chat without the
    // notice, for the moment that takes.
    reportOnboardingAction(agent ? 'finished_with_buddy' : 'finished_without_buddy', serverId);
    await switchServersStore.setActive(serverId);
    try {
      await Promise.all([
        openBuddyAfterOnboarding(serverId, agent),
        readFreeBetaBeforeLanding(serverId),
        agent && queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, serverId] }),
      ]);
    } catch (error) {
      reportOnboardingAction('buddy_open_failed', serverId, 'failure');
      throw error;
    }
    onboardingStore.reset();
  };

  // The server as the list has it, not as the flow remembers it: it can be
  // deleted from under the flow once the window is the workspace again for a
  // view that does not need one.
  const server = switchServersStore.serverById(pageServerId());

  const exit =
    onboardingStore.fromApp !== null
      ? { label: 'Back to the app', onExit: backToApp }
      : server !== null && !nothingToOpenOn(server.id)
        ? { label: 'Finish later', onExit: () => finish(server.id, 'finish_later') }
        : onboardingStore.rehearsal
          ? { label: 'Back to the app', onExit: () => finish(null, 'back_to_app') }
          : null;

  const cloud = useSwitchCloud();
  const [cloudAttempt, setCloudAttempt] = useState<{ connecting: boolean; error: string | null }>({
    connecting: false,
    error: null,
  });

  /** Register Switch Cloud and go straight to signing in to it: there is nothing to ask first. */
  const connectToCloud = () => {
    setCloudAttempt({ connecting: true, error: null });
    switchServersStore.connectToSwitchCloud().then(
      (added) => {
        setCloudAttempt({ connecting: false, error: null });
        connectedTo(added, 'cloud');
      },
      (cause) => {
        const failure = describeFailure(cause, 'Could not connect to Switch Cloud.');
        setCloudAttempt({
          connecting: false,
          error: failure.detail ? `${failure.headline} ${failure.detail}` : failure.headline,
        });
      }
    );
  };

  const cloudChoice: CloudChoiceState =
    cloud.kind === 'open' ? { ...cloud, ...cloudAttempt, onConnect: connectToCloud } : cloud;

  return (
    <WizardChromeProvider chrome="page" exit={exit}>
      {/* Keyed by page, so each one opens afresh, with its entrance. The
          workspace pages share one key, so what the server asks in front of
          them is asked once for both rather than again on the way between. */}
      <Fragment key={page === 'createWorkspace' ? 'pickWorkspace' : page}>
        {lost
          ? null
          : currentPage(
              server,
              cloudChoice,
              exit,
              goTo,
              back,
              finish,
              finishWithBuddy,
              finishOnHome
            )}
      </Fragment>
    </WizardChromeProvider>
  );
});

/**
 * Whether every workspace this install holds on `serverId` is one that can no
 * longer be opened: what is left after leaving the only organization the
 * account was in there. Finishing later would select one of them and open a
 * Home refused on every read, with no way back out, so the flow offers no
 * Finish later then; joining or setting up a workspace is the way on. A
 * server's own first row, before it is matched to a workspace, can be opened,
 * so a first sign-up there still may finish later.
 */
function nothingToOpenOn(serverId: string): boolean {
  const held = workspacesStore.onServer(serverId);
  return (
    held.length > 0 &&
    held.every((workspace) => workspaceUnavailability(workspace, held.length) !== null)
  );
}

/**
 * The server the page on screen is the setup of, if it has one yet: the one a
 * managed path brought up, while its page is on screen, or the one signed in
 * to on the pages after.
 */
function pageServerId(): string | null {
  const page = onboardingStore.page;
  if (onboardingStore.registeredOn?.page === page) return onboardingStore.registeredOn.serverId;
  if (CHOICE_FOR_PAGE[page] !== 'external') return null;
  return onboardingStore.serverId;
}

/**
 * A server was added or found: sign in to it, unless this Console is signed in
 * already — replaying these pages against a server it knows — when the
 * workspace is next.
 */
function connectedTo(server: SwitchServer, via: 'external' | 'cloud'): void {
  const signedIn = switchServersStore.isConnected(server.id);
  onboardingStore.connected(server, via, signedIn);
  if (!signedIn) reportPage('signIn');
}

function choiceForPage(page: OnboardingPage): AddServerChoiceName {
  const choice = CHOICE_FOR_PAGE[page];
  if (choice === 'external' && page !== 'connect' && onboardingStore.via !== 'external')
    return onboardingStore.via;
  return choice;
}

function reportPage(page: OnboardingPage): void {
  const step = STEP_FOR_PAGE[page];
  if (step === null) return;
  report('add_server_step', {
    step,
    choice: choiceForPage(page),
    first_run: true,
    rehearsal: onboardingStore.rehearsal,
  });
}

function currentPage(
  server: SwitchServer | null,
  cloud: CloudChoiceState,
  exit: WizardExit | null,
  goTo: (page: OnboardingPage) => void,
  back: () => void,
  finish: (serverId: string | null, how?: FinishAction) => void,
  finishWithBuddy: (
    serverId: string,
    agent: { agentId: string; name: string } | null
  ) => Promise<void>,
  finishOnHome: (serverId: string, how: 'finished' | 'finished_buddy_not_offered') => Promise<void>
) {
  switch (onboardingStore.page) {
    case 'welcome':
      if (onboardingStore.introPending)
        return <OnboardingIntro onDone={() => onboardingStore.introPlayed()} />;
      return (
        <WelcomePage
          onContinue={() => goTo('howToRun')}
          onLeave={onboardingStore.rehearsal ? () => finish(null, 'back_to_app') : null}
        />
      );
    case 'howToRun':
      return (
        <HowToRunPage
          cloud={cloud}
          onBack={back}
          onLocal={() => goTo('local')}
          onExternal={() => goTo('connect')}
        />
      );
    case 'local':
      return (
        <LocalSetupProgress
          onBack={back}
          onDone={(serverId) => {
            // Console signed in to the stack it runs as its admin: the
            // workspace is next, not a sign-in page.
            const started = serverId === null ? null : switchServersStore.serverById(serverId);
            if (started) onboardingStore.startedLocally(started);
            else finish(serverId);
          }}
          onRegistered={(serverId) => onboardingStore.registered('local', serverId)}
        />
      );
    case 'signIn':
      // Needs the server the previous page added; without one the flow goes
      // back to the page that makes it rather than drawing a form against nothing.
      if (server === null) break;
      return (
        <SignInStep
          server={server}
          onBack={back}
          onClose={null}
          onSignedIn={() => goTo('pickWorkspace')}
        />
      );
    case 'pickWorkspace':
    case 'createWorkspace':
      if (server === null) break;
      return (
        <OrganizationPlace server={server} goTo={goTo} back={back} finishOnHome={finishOnHome} />
      );
    case 'meetBuddy': {
      if (server === null) break;
      const workspaceId = workspacesStore.idOnServerInScope(server.id);
      // The buddy belongs to a workspace; with none open there is one to choose first.
      if (workspaceId === null)
        return (
          <OrganizationPlace server={server} goTo={goTo} back={back} finishOnHome={finishOnHome} />
        );
      return (
        <ServerSteps server={server} place="buddy">
          <MeetBuddyReached serverId={server.id}>
            <GetStartedExit serverId={server.id} exit={exit}>
              <BuddyStep
                serverId={server.id}
                workspaceId={workspaceId}
                onCreated={(agent) => void finishWithBuddy(server.id, agent)}
                onSetupOpened={() =>
                  report(
                    'onboarding_page',
                    {
                      page: 'provider_setup',
                      path: onboardingStore.via,
                      rehearsal: onboardingStore.rehearsal,
                    },
                    server.id
                  )
                }
                onSkip={() => void finishWithBuddy(server.id, null)}
                onHasBuddy={() => void finishOnHome(server.id, 'finished')}
                onNotOffered={() => void finishOnHome(server.id, 'finished_buddy_not_offered')}
              />
            </GetStartedExit>
          </MeetBuddyReached>
        </ServerSteps>
      );
    }
    case 'connect':
      break;
  }

  return (
    <ExternalServerStep
      initialUrl={null}
      initialName={null}
      serverId={null}
      isEdit={false}
      firstRun
      existing={server}
      // Also drawn for a later page whose server is gone, so its Back is the
      // address form's own rather than that page's.
      onBack={() => goTo('howToRun')}
      onClose={() => goTo('howToRun')}
      onSuccess={() => finish(server?.id ?? null)}
      onConnected={(added) => connectedTo(added, 'external')}
    />
  );
}

/**
 * Choosing or setting up the organization, behind what the server asks first
 * (the license). The picker goes on to the form by itself when there is
 * nothing to choose.
 */
const OrganizationPlace = observer(function OrganizationPlace({
  server,
  goTo,
  back,
  finishOnHome,
}: {
  server: SwitchServer;
  goTo: (page: OnboardingPage) => void;
  back: () => void;
  finishOnHome: (serverId: string, how: 'finished') => Promise<void>;
}) {
  // Someone who already has a switch-buddy in the workspace they picked has
  // nothing to meet: the picker stays up while that is read, then the app
  // opens, with no buddy page drawn for the moment in between.
  const afterPicked = async () => {
    let agents: ManagedAgentView[] | null;
    try {
      agents = await rpc.managedAgents.list(server.id);
    } catch (cause) {
      log.warn('onboarding: could not read the agents of the workspace picked', { cause });
      // The buddy page reads them itself, and says so when it cannot.
      goTo('meetBuddy');
      return;
    }
    if (agents !== null && findBuddy(agents) !== null) {
      reportBuddyStep('opened_existing', null, server.id);
      await finishOnHome(server.id, 'finished');
    } else goTo('meetBuddy');
  };
  return (
    <ServerSteps server={server} place="organization">
      {onboardingStore.page === 'createWorkspace' ? (
        <CreateWorkspacePage
          server={server}
          // Nothing to go back to when the account is in no workspace and has
          // no invitation: the picker sent the user straight here.
          onBack={onboardingStore.previousPage === null ? null : back}
          onCreated={() => goTo('meetBuddy')}
        />
      ) : (
        <PickWorkspacePage
          server={server}
          onBack={back}
          onPicked={() => void afterPicked()}
          onCreate={() => goTo('createWorkspace')}
        />
      )}
    </ServerSteps>
  );
});

/**
 * The way out of getting started with switch-buddy, as the dashboard offers
 * it: Finish later only on a test server (one where a test account can be
 * reset), where getting started is tried out; elsewhere it has Skip for now
 * and no way out. A flow opened from the app, or walked through again on
 * purpose, keeps its way back to the app.
 */
const GetStartedExit = observer(function GetStartedExit({
  serverId,
  exit,
  children,
}: {
  serverId: string;
  /** The flow's way out, as every other page offers it. */
  exit: WizardExit | null;
  children: ReactNode;
}) {
  useEffect(() => {
    void switchServersStore.ensureAuthConfig(serverId);
  }, [serverId]);
  const testServer = switchServersStore.authConfigFor(serverId)?.testAccountResetEnabled === true;
  const kept = onboardingStore.fromApp !== null || onboardingStore.rehearsal || testServer;
  return (
    <WizardChromeProvider chrome="page" exit={kept ? exit : null}>
      {children}
    </WizardChromeProvider>
  );
});

/** Reports Meet switch-buddy as reached once it is on screen, past what the server asked in front of it. */
function MeetBuddyReached({ serverId, children }: { serverId: string; children: ReactNode }) {
  useEffect(() => {
    report(
      'onboarding_page',
      { page: 'meet_buddy', path: onboardingStore.via, rehearsal: onboardingStore.rehearsal },
      serverId
    );
  }, [serverId]);
  return <>{children}</>;
}
