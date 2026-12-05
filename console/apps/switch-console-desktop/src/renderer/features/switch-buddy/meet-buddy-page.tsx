import { buddyIntroLines } from '@switch-console/chat-ui/components/buddy-intro-lines';
import type { BuddyLogin } from '@switch-console/chat-ui/components/buddy-login-form';
import type { BuddyLoginFailure } from '@switch-console/chat-ui/components/buddy-provider-choice';
import { MeetBuddyIntro } from '@switch-console/chat-ui/components/meet-buddy-intro';
import { BUDDY_PROVIDER_ASK } from '@switch-console/chat-ui/model/buddy-setup';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { observer } from 'mobx-react-lite';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { OnboardingSurface, useWizardExit } from '@renderer/lib/ui/wizard-frame';
import {
  type AgentProviderId,
  offeredAgentProviders,
} from '@shared/core/providers/agent-provider-registry';
import { BuddyAvatar } from './buddy-avatar';
import { BuddyComputerConsent } from './buddy-computer-consent';
import { findBuddy, firstNameOf } from './buddy-identity';
import { buddyPerson } from './buddy-person';
import { buddyPlacement } from './buddy-placement';
import { buddyProviders, startButtons } from './buddy-providers';
import { reportBuddyStep } from './buddy-telemetry';
import { CloudBuddySettingUp } from './cloud-buddy-setting-up';
import { CloudBuddyStart } from './cloud-buddy-start';
import { ComputerNote } from './provider-cards';
import { ProviderSetup } from './provider-setup';
import { StartChoices } from './start-choices';
import { useCloudBuddyMachine } from './use-cloud-buddy-machine';
import { useStartBuddy } from './use-start-buddy';
import { useThisComputer } from './use-this-computer';

/**
 * How long the page waits for the provider checks before offering what is
 * ready anyway: a provider whose check never comes back must not hold the rest.
 */
const CHECK_PATIENCE_MS = 45_000;

/**
 * Meet switch-buddy: who it is, in its own short lines, and the quickest way
 * to start it.
 *
 * Where the buddy runs follows the server, as on the web dashboard: where the
 * server offers this person a cloud box (`cloudOffered`, its `hosted_agents`
 * flag, and its answer that they can have one or already have one), the buddy
 * goes on that box; everywhere else it runs on this computer. On the box it
 * is set up as the dashboard's Get started does it: buddy asks for an AI
 * provider, the person picks one and gives it a login, held while the box
 * starts, then buddy sets itself up there in its own frame
 * (`CloudBuddySettingUp`) and its chat opens. "Rather run switch-buddy on
 * this computer?" is asked beside the providers. Once on the box for this
 * visit it stays there unless the person picks this computer. The box is
 * called Switch Cloud only on Switch Cloud (its `switch_cloud` flag): a
 * self-hosted server can have cloud boxes too.
 *
 * Someone who already has a buddy (made on the dashboard, or replaying these
 * pages) is offered to open it and nothing else; until their agents are known
 * nothing can be picked, so a buddy that exists is never offered a second.
 *
 * On this computer, a provider already installed and signed in is offered
 * straight away, for the first two; the others, and providers still to set
 * up, are behind "Use other AI providers". With none signed in it can be
 * skipped, for the chat to open without the buddy, asking for a provider
 * there. A computer that does not run agents for the workspace yet says so,
 * with the button that lets Switch run agents here once the person confirms;
 * until then the providers Console found as onboarding opened are what the
 * page goes by. Picking one of those while it is off asks the same
 * confirmation, and starts the buddy with it once the computer is on.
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
  const exit = useWizardExit();
  const [settingUp, setSettingUp] = useState(false);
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
  // The Start buttons appear once, together, and stay as they first were:
  // the row would change under the eye if each were added as its check came
  // back.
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
  // Switch Cloud by name only on Switch Cloud: a self-hosted server can run
  // cloud boxes too.
  const cloudPlace = flags.switch_cloud ? 'Switch Cloud' : 'your cloud box';
  // The person chose this computer over their cloud box.
  const [hereInstead, setHereInstead] = useState(false);
  const where = !agentsKnown ? 'checking' : hereInstead ? 'local' : placement.kind;
  const cloud = useCloudBuddyMachine({
    serverId,
    workspaceId,
    enabled: where === 'cloud' && existing === null,
  });
  const local = where === 'local' && existing === null;
  // On the cloud box: the providers to pick from, or setting up with the one picked.
  const [cloudPage, setCloudPage] = useState<
    | { kind: 'choose'; failure: BuddyLoginFailure | null }
    | { kind: 'setting-up'; provider: AgentProviderId; login: BuddyLogin | null }
  >({ kind: 'choose', failure: null });
  const onCloud = where === 'cloud' && existing === null;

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
  const { starting, error, start } = useStartBuddy({
    serverId,
    workspaceId,
    computer,
    onCreated,
  });
  // A provider picked while this computer runs no agents for Switch: it waits
  // on the person allowing it, and is forgotten if they do not.
  const [pickedWhileOff, setPickedWhileOff] = useState<string | null>(null);
  const asking = computer.kind === 'off' ? pickedWhileOff : null;
  const pick = (providerId: string) => {
    if (computer.kind === 'off') {
      reportBuddyStep('computer_consent_shown', providerId, serverId);
      setPickedWhileOff(providerId);
    } else start(providerId);
  };
  const turnOnAndStart = (providerId: string) => {
    reportBuddyStep('computer_turned_on', providerId, serverId);
    setPickedWhileOff(null);
    void thisComputer.turnOn();
    start(providerId);
  };
  const retryComputer = () => {
    reportBuddyStep('computer_retry', null, serverId);
    thisComputer.retry();
  };
  const firstName = firstNameOf(buddyPerson(serverId).name);
  // The opening plays once: back from setting up a provider, it is at rest.
  const introPlayed = useRef(false);

  const skip = () => {
    reportBuddyStep('skip', null, serverId);
    onSkip();
  };

  const openSetup = () => {
    reportBuddyStep('setup_opened', null, serverId);
    onSetupOpened();
    setSettingUp(true);
  };

  const header = (
    <div className="flex flex-col items-center gap-2 text-center">
      <BuddyAvatar size={48} shape="tile" />
      <h1 className="mt-2 text-2xl font-semibold">Meet switch-buddy</h1>
    </div>
  );

  // Kept up once started, even when the buddy it makes turns up among the
  // person's agents before buddy has said it is ready.
  if (where === 'cloud' && cloudPage.kind === 'setting-up') {
    const { provider } = cloudPage;
    return (
      <CloudBuddySettingUp
        serverId={serverId}
        workspaceId={workspaceId}
        switchCloud={flags.switch_cloud}
        cloud={cloud}
        provider={provider}
        login={cloudPage.login}
        onRefused={(reason) => setCloudPage({ kind: 'choose', failure: { provider, reason } })}
        onBack={() => setCloudPage({ kind: 'choose', failure: null })}
        onCreated={onCreated}
      />
    );
  }

  if (settingUp)
    return (
      <OnboardingSurface
        key="setup"
        exit={exit}
        footer={
          <>
            <Button
              variant="outline"
              onClick={() => {
                reportBuddyStep('back', null, serverId);
                setSettingUp(false);
              }}
            >
              Back
            </Button>
            <Button variant="ghost" onClick={skip}>
              Skip for now
            </Button>
          </>
        }
      >
        {header}
        <ProviderSetup
          serverId={serverId}
          workspaceId={workspaceId}
          onCreated={onCreated}
          thisComputer={thisComputer}
        />
      </OnboardingSurface>
    );

  // The other place it can run, once the person's agents are known to hold no
  // buddy. On the cloud box it is offered beside the question instead.
  const otherPlace =
    existing !== null || !agentsKnown
      ? null
      : where === 'unknown'
        ? { label: 'Run switch-buddy on this computer instead', here: true }
        : hereInstead
          ? { label: `Run switch-buddy on ${cloudPlace} instead`, here: false }
          : null;

  return (
    <OnboardingSurface
      key="meet"
      exit={exit}
      // The opening scene stages its own entrance.
      enter={introPlayed.current}
      footer={
        existing ? (
          <Button
            onClick={() => {
              reportBuddyStep('opened_existing', null, serverId);
              onCreated(existing);
            }}
          >
            Open switch-buddy
          </Button>
        ) : onCloud ? (
          <Button variant="ghost" onClick={skip}>
            Skip for now
          </Button>
        ) : null
      }
    >
      <MeetBuddyIntro
        avatar={false}
        lastLineId={null}
        lines={
          onCloud
            ? [...buddyIntroLines(firstName, 'Console'), BUDDY_PROVIDER_ASK]
            : buddyIntroLines(firstName, 'Console')
        }
        play={!introPlayed.current}
        onPlayed={() => {
          introPlayed.current = true;
        }}
        after={
          existing || agentsError || where === 'unknown' ? null : where === 'checking' ? (
            <StartChoices
              checking
              ready={[]}
              readyTag="Signed in locally"
              starting={null}
              onStart={() => {}}
              onSetUp={() => {}}
              onSkip={skip}
            />
          ) : where === 'cloud' ? (
            <CloudBuddyStart
              serverId={serverId}
              switchCloud={flags.switch_cloud}
              state={cloud.state}
              failure={cloudPage.kind === 'choose' ? cloudPage.failure : null}
              onRetry={cloud.retry}
              onStart={(provider, login) => setCloudPage({ kind: 'setting-up', provider, login })}
              onHere={() => {
                setPickedWhileOff(null);
                setHereInstead(true);
              }}
            />
          ) : (
            <div className="flex flex-col gap-3">
              <StartChoices
                checking={computer.kind !== 'failed' && !checked}
                ready={ready}
                readyTag="Signed in locally"
                starting={starting}
                onStart={pick}
                onSetUp={openSetup}
                onSkip={skip}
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
            </div>
          )
        }
      />
      {local && computer.kind === 'off' && asking === null && (
        <div className="flex justify-center">
          <ComputerNote
            serverId={serverId}
            computer={computer}
            onRetry={retryComputer}
            onTurnOn={() => {
              reportBuddyStep('computer_turned_on', null, serverId);
              void thisComputer.turnOn();
            }}
          />
        </div>
      )}
      {local && computer.kind === 'failed' && (
        <Failure message={computer.error} onRetry={retryComputer} />
      )}
      {!existing && agentsError && (
        <Failure message={agentsError} onRetry={() => void agents.refetch()} />
      )}
      {!existing && !agentsError && placement.kind === 'unknown' && where === 'unknown' && (
        <Failure
          message={failureText(
            placement.error,
            'Could not check whether switch-buddy can run on a cloud box for you.'
          )}
          onRetry={() => void cloudMachines.refetch()}
        />
      )}
      {!existing && error && (
        <p role="alert" className="text-center text-sm text-destructive">
          {error}
        </p>
      )}
      {otherPlace && (
        <div className="flex justify-center">
          <Button
            variant="ghost"
            size="sm"
            disabled={starting !== null}
            onClick={() => {
              setPickedWhileOff(null);
              setHereInstead(otherPlace.here);
            }}
          >
            {otherPlace.label}
          </Button>
        </div>
      )}
    </OnboardingSurface>
  );
});

/** Why something the page needs failed, with Try again. */
function Failure({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div className="flex flex-col items-center gap-2">
      <p role="alert" className="text-center text-sm text-destructive">
        {message}
      </p>
      <Button variant="outline" size="sm" onClick={onRetry}>
        Try again
      </Button>
    </div>
  );
}
