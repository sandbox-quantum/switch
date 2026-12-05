import type { BuddyLogin } from '@switch-console/chat-ui/components/buddy-login-form';
import type { BuddyLoginFailure } from '@switch-console/chat-ui/components/buddy-provider-choice';
import { BuddyStartCard } from '@switch-console/chat-ui/components/buddy-start-card';
import {
  GetStartedAlert,
  GetStartedHint,
  GetStartedLimit,
  HINT_LINK_CLASS,
  MeetBuddyScreen,
  ProviderScreen,
} from '@switch-console/chat-ui/components/get-started';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { observer } from 'mobx-react-lite';
import { useEffect, useMemo, useState } from 'react';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import {
  FirstRunBackdrop,
  GetStartedWindowFrame,
} from '@renderer/features/onboarding/first-run-frame';
import { AgentIcon } from '@renderer/lib/components/agent-icon';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import {
  type AgentProviderId,
  offeredAgentProviders,
} from '@shared/core/providers/agent-provider-registry';
import { BuddyComputerConsent } from './buddy-computer-consent';
import { findBuddy, firstNameOf } from './buddy-identity';
import { buddyPerson } from './buddy-person';
import { buddyPlacement } from './buddy-placement';
import { buddyProviders, startButtons } from './buddy-providers';
import { reportBuddyStep } from './buddy-telemetry';
import { CloudBuddySettingUp } from './cloud-buddy-setting-up';
import { cloudBoxNames, CloudProviderChoice } from './cloud-buddy-start';
import { LocalBuddySettingUp } from './local-buddy-setting-up';
import { ProviderSetup } from './provider-setup';
import { useCloudBuddyMachine } from './use-cloud-buddy-machine';
import { useThisComputer } from './use-this-computer';

/**
 * How long the page waits for the provider checks before offering what is
 * ready anyway: a provider whose check never comes back must not hold the rest.
 */
const CHECK_PATIENCE_MS = 45_000;

/** Where the person meets switch-buddy, for its line "or right here in …". */
const HERE = 'Console';

/**
 * Which page of getting started is on screen. `start` is the first: Set up
 * an AI provider on a cloud box, Meet switch-buddy on this computer.
 * `providers` is Set up an AI provider again, with the login setting up could
 * not use (`failure`). `setting-up` is Setting up switch-buddy, on the place
 * it was started on.
 */
type Page =
  | { kind: 'start' }
  | { kind: 'providers'; failure: BuddyLoginFailure | null }
  | {
      kind: 'setting-up';
      place: 'cloud' | 'local';
      provider: AgentProviderId;
      login: BuddyLogin | null;
    };

/**
 * Getting started with switch-buddy, page for page as the web dashboard's Get
 * started draws it (`get-started` in chat-ui): Meet switch-buddy, Set up an
 * AI provider, Setting up switch-buddy, and then its chat.
 *
 * Where the buddy runs follows the server, as on the dashboard: where the
 * server offers this person a cloud box (`cloudOffered`, its `hosted_agents`
 * flag, and its answer that they can have one or already have one), the buddy
 * goes on that box, and getting started opens on choosing its AI provider,
 * as the dashboard does: the login given there is held while the box starts,
 * and handed over once it runs. Everywhere else it runs on this computer, as
 * the dashboard runs it on a device of the person's own: Meet switch-buddy
 * offers the providers already signed in here, the rest are a page further,
 * and Setting up switch-buddy makes it here. A computer that does not run
 * agents for the workspace yet asks the person, in plain words, before it
 * does. Running it in the other place is offered at the foot of the card.
 * Once on the box for this visit it stays there unless the person picks this
 * computer. The box is called Switch Cloud only on Switch Cloud (its
 * `switch_cloud` flag): a self-hosted server can have cloud boxes too.
 *
 * Someone who already has a buddy (made on the dashboard, or replaying these
 * pages) is offered to open it and nothing else; until their agents are known
 * nothing is offered, so a buddy that exists is never offered a second.
 */
export const MeetBuddyPage = observer(function MeetBuddyPage({
  serverId,
  workspaceId,
  cloudOffered,
  onCreated,
  onSkip,
  onSetupOpened,
}: {
  serverId: string;
  workspaceId: string;
  /** The server's flags offer agents on cloud boxes (`hosted_agents`), as read before this page. */
  cloudOffered: boolean;
  onCreated: (agent: { agentId: string; name: string }) => void;
  onSkip: () => void;
  /** The person opened the other providers' setup, for the page that holds this one to count. */
  onSetupOpened: () => void;
}) {
  const [page, setPage] = useState<Page>({ kind: 'start' });
  const thisComputer = useThisComputer(serverId, workspaceId);
  const { state: computer, earlyProviders } = thisComputer;
  // What this computer's controller reports, or until it does, what Console
  // found checking the providers as onboarding opened.
  const reported = useMemo(
    () =>
      computer.kind === 'ready'
        ? computer.machine
        : earlyProviders
          ? { providers: earlyProviders }
          : null,
    [computer, earlyProviders]
  );
  const flags = useFeatureFlags(serverId);
  const providers = useMemo(
    () => buddyProviders(offeredAgentProviders(flags), reported),
    [reported, flags]
  );
  const [outOfPatience, setOutOfPatience] = useState(false);
  const machineReady = reported !== null;
  // Counted from when the page opens, not from the first report: a computer
  // that never reports must not leave a spinner with nothing to press.
  useEffect(() => {
    const timer = setTimeout(() => setOutOfPatience(true), CHECK_PATIENCE_MS);
    return () => clearTimeout(timer);
  }, []);
  // The providers to start with appear once, together, and stay as they
  // first were: the row would change under the eye if each were added as its
  // check came back.
  const decided = machineReady || outOfPatience ? startButtons(providers, outOfPatience) : null;
  const [firstDecided, setFirstDecided] = useState<string[] | null>(null);
  useEffect(() => {
    if (decided && firstDecided === null) setFirstDecided(decided.map((provider) => provider.id));
  }, [decided, firstDecided]);
  const checked = firstDecided !== null;
  const ready = useMemo(
    () => (firstDecided ?? []).flatMap((id) => providers.filter((provider) => provider.id === id)),
    [firstDecided, providers]
  );
  const agents = useManagedAgents(serverId);
  const existing = findBuddy(agents.data);
  const agentsKnown = agents.data !== undefined;
  const agentsError =
    !agentsKnown && agents.error
      ? failureText(agents.error, 'Could not check whether you already have a switch-buddy.')
      : null;

  const cloudMachines = useCloudMachines(cloudOffered ? serverId : null);
  const [placedInCloud, setPlacedInCloud] = useState(false);
  const placement = buddyPlacement({
    cloudOffered,
    cloudMachines: cloudMachines.data,
    error: cloudMachines.error,
    placedInCloud,
  });
  if (placement.kind === 'cloud' && !placedInCloud) setPlacedInCloud(true);
  const names = cloudBoxNames(flags.switch_cloud);
  // The person chose this computer over their cloud box.
  const [hereInstead, setHereInstead] = useState(false);
  const where = !agentsKnown ? 'checking' : hereInstead ? 'local' : placement.kind;
  const cloud = useCloudBuddyMachine({
    serverId,
    workspaceId,
    enabled: where === 'cloud' && existing === null,
  });
  const local = where === 'local' && existing === null;

  // Where the check of this computer's providers left the person, once each:
  // it gave up waiting for the computer, or found nothing signed in to start with.
  useEffect(() => {
    if (local && outOfPatience && !machineReady)
      reportBuddyStep('providers_gave_up', null, serverId);
  }, [local, outOfPatience, machineReady, serverId]);
  useEffect(() => {
    if (local && firstDecided !== null && firstDecided.length === 0)
      reportBuddyStep('no_provider_ready', null, serverId);
  }, [local, firstDecided, serverId]);
  useEffect(() => {
    if (local && computer.kind === 'failed') reportBuddyStep('computer_failed', null, serverId);
  }, [local, computer.kind, serverId]);

  // A provider picked while this computer runs no agents for Switch: it waits
  // on the person allowing it, and is forgotten if they do not.
  const [pickedWhileOff, setPickedWhileOff] = useState<AgentProviderId | null>(null);
  const asking = computer.kind === 'off' ? pickedWhileOff : null;
  const settingUpHere = (provider: AgentProviderId) => {
    reportBuddyStep('start', provider, serverId);
    setPage({ kind: 'setting-up', place: 'local', provider, login: null });
  };
  const pick = (provider: AgentProviderId) => {
    if (computer.kind === 'off') {
      reportBuddyStep('computer_consent_shown', provider, serverId);
      setPickedWhileOff(provider);
    } else settingUpHere(provider);
  };
  const turnOnAndStart = (provider: AgentProviderId) => {
    reportBuddyStep('computer_turned_on', provider, serverId);
    setPickedWhileOff(null);
    void thisComputer.turnOn();
    settingUpHere(provider);
  };
  const retryComputer = () => {
    reportBuddyStep('computer_retry', null, serverId);
    thisComputer.retry();
  };
  const moveTo = (here: boolean) => {
    setPickedWhileOff(null);
    setHereInstead(here);
    setPage({ kind: 'start' });
  };
  const firstName = firstNameOf(buddyPerson(serverId).name);

  const skip = () => {
    reportBuddyStep('skip', null, serverId);
    onSkip();
  };
  const openSetup = () => {
    reportBuddyStep('setup_opened', null, serverId);
    onSetupOpened();
    setPage({ kind: 'providers', failure: null });
  };
  const refused = (provider: AgentProviderId) => (reason: string) =>
    setPage({ kind: 'providers', failure: { provider, reason } });
  const backToProviders = () => setPage({ kind: 'providers', failure: null });

  // Kept up once started, even when the buddy it makes turns up among the
  // person's agents before buddy has said it is ready.
  if (page.kind === 'setting-up') {
    const { provider } = page;
    return page.place === 'cloud' ? (
      <CloudBuddySettingUp
        serverId={serverId}
        workspaceId={workspaceId}
        switchCloud={flags.switch_cloud}
        cloud={cloud}
        provider={provider}
        login={page.login}
        onRefused={refused(provider)}
        onBack={backToProviders}
        onCreated={onCreated}
      />
    ) : (
      <LocalBuddySettingUp
        serverId={serverId}
        workspaceId={workspaceId}
        thisComputer={thisComputer}
        provider={provider}
        onRefused={refused(provider)}
        onBack={backToProviders}
        onCreated={onCreated}
      />
    );
  }

  if (existing)
    return (
      <MeetBuddyScreen
        Frame={GetStartedWindowFrame}
        firstName={firstName}
        here={HERE}
        actions={
          <Button
            onClick={() => {
              reportBuddyStep('opened_existing', null, serverId);
              onCreated(existing);
            }}
          >
            Open switch-buddy
          </Button>
        }
      >
        {null}
      </MeetBuddyScreen>
    );

  if (agentsError)
    return (
      <MeetBuddyScreen
        Frame={GetStartedWindowFrame}
        firstName={firstName}
        here={HERE}
        actions={<Button onClick={() => void agents.refetch()}>Try again</Button>}
      >
        <GetStartedAlert>{agentsError}</GetStartedAlert>
      </MeetBuddyScreen>
    );

  // Nothing is said until the server has said where buddy runs and that the
  // person has none yet: buddy's first lines are those of the page it opens on.
  if (where === 'checking') return <FirstRunBackdrop />;

  if (where === 'unknown')
    return (
      <MeetBuddyScreen
        Frame={GetStartedWindowFrame}
        firstName={firstName}
        here={HERE}
        actions={<Button onClick={() => void cloudMachines.refetch()}>Try again</Button>}
      >
        <GetStartedAlert>
          {failureText(
            placement.kind === 'unknown' ? placement.error : null,
            'Could not check whether switch-buddy can run on a cloud box for you.'
          )}
        </GetStartedAlert>
        <PlaceHint
          lead={null}
          label="Run it on this computer instead"
          onPick={() => moveTo(true)}
        />
      </MeetBuddyScreen>
    );

  if (where === 'cloud') {
    const runHere = (lead: string) => (
      <PlaceHint lead={lead} label="Run it on this computer instead" onPick={() => moveTo(true)} />
    );
    // A limit, not a failure: Meet switch-buddy says it, with this computer as the way on.
    if (cloud.state.kind === 'full')
      return (
        <MeetBuddyScreen
          Frame={GetStartedWindowFrame}
          firstName={firstName}
          here={HERE}
          actions={
            <Button variant="ghost" onClick={skip}>
              Skip for now
            </Button>
          }
        >
          <GetStartedLimit title={cloud.state.notice.title} line={cloud.state.notice.line} />
          {runHere('You can still run switch-buddy on this computer.')}
        </MeetBuddyScreen>
      );
    const { state } = cloud;
    return (
      <ProviderScreen
        Frame={GetStartedWindowFrame}
        firstPage
        onBack={() => {}}
        onSkip={skip}
        retry={state.kind === 'failed' && state.retryable ? cloud.retry : null}
      >
        <CloudProviderChoice
          serverId={serverId}
          switchCloud={flags.switch_cloud}
          state={state}
          failure={page.kind === 'providers' ? page.failure : null}
          hint={runHere(`switch-buddy runs on your ${names.box}.`)}
          onStart={(provider, login) =>
            setPage({ kind: 'setting-up', place: 'cloud', provider, login })
          }
        />
      </ProviderScreen>
    );
  }

  // On this computer. The cloud box, where the person chose this computer over it.
  const runOnBox = hereInstead ? (
    <PlaceHint
      lead="switch-buddy runs on this computer."
      label={`Run it on ${names.place} instead`}
      onPick={() => moveTo(false)}
    />
  ) : null;

  if (page.kind === 'providers')
    return (
      <ProviderScreen
        Frame={GetStartedWindowFrame}
        firstPage={false}
        onBack={() => {
          reportBuddyStep('back', null, serverId);
          setPage({ kind: 'start' });
        }}
        onSkip={skip}
        retry={null}
      >
        {page.failure && <GetStartedAlert>{page.failure.reason}</GetStartedAlert>}
        <ProviderSetup
          serverId={serverId}
          workspaceId={workspaceId}
          onCreated={onCreated}
          handOff={(provider) => settingUpHere(provider as AgentProviderId)}
          thisComputer={thisComputer}
        />
      </ProviderScreen>
    );

  return (
    <MeetBuddyScreen
      Frame={GetStartedWindowFrame}
      firstName={firstName}
      here={HERE}
      actions={
        computer.kind === 'failed' ? <Button onClick={retryComputer}>Try again</Button> : null
      }
    >
      <BuddyStartCard
        heading={null}
        checking={computer.kind !== 'failed' && !checked}
        ready={ready}
        starting={null}
        onStart={(provider) => pick(provider as AgentProviderId)}
        onSetUp={openSetup}
        onSkip={skip}
        icon={(id, size) => <AgentIcon id={id} size={size} />}
        readyTag="Signed in on this computer"
        info={null}
      />
      {asking !== null && (
        <BuddyComputerConsent
          serverId={serverId}
          confirmLabel="Allow and start"
          onCancel={() => {
            reportBuddyStep('computer_cancelled', asking, serverId);
            setPickedWhileOff(null);
          }}
          onConfirm={() => turnOnAndStart(asking)}
        />
      )}
      {computer.kind === 'failed' && <GetStartedAlert>{computer.error}</GetStartedAlert>}
      {runOnBox}
    </MeetBuddyScreen>
  );
});

/** Another place switch-buddy can run, as a line at the foot of the card with the way there. */
function PlaceHint({
  lead,
  label,
  onPick,
}: {
  /** Where it runs now, or why the other place; null for nothing before the link. */
  lead: string | null;
  label: string;
  onPick: () => void;
}) {
  return (
    <GetStartedHint>
      {lead && `${lead} `}
      <button
        type="button"
        className={`${HINT_LINK_CLASS} font-medium text-foreground`}
        onClick={onPick}
      >
        {label}
      </button>
    </GetStartedHint>
  );
}
