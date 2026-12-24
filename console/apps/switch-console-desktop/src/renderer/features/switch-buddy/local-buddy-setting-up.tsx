import { GetStartedAlert, SettingUpScreen } from '@switch-console/chat-ui/components/get-started';
import { buddySetupLines, buddySetupStages } from '@switch-console/chat-ui/model/buddy-setup';
import { useBuddySetup } from '@switch-console/chat-ui/model/use-buddy-setup';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useEffect } from 'react';
import { GetStartedWindowFrame } from '@renderer/features/onboarding/first-run-frame';
import { failureText } from '@renderer/lib/errors/describe-failure';
import {
  type AgentProviderId,
  providerDisplayName,
} from '@shared/core/providers/agent-provider-registry';
import { buddyPerson } from './buddy-person';
import { buddyProviders } from './buddy-providers';
import { reportBuddyStep } from './buddy-telemetry';
import { REPORTED } from './cloud-buddy-setting-up';
import { BOX_PROVIDERS_PATIENCE_MS, useHeldFor } from './cloud-buddy-start';
import { createBuddy } from './create-buddy';
import type { ThisComputer } from './use-this-computer';

/** What the setup is called on this computer, as the dashboard says it of a device of the person's own. */
const DEVICE = 'this computer';

/** This computer signs in to its providers itself: Switch is never handed a login for it here. */
function noLoginHere(): never {
  throw new Error('This computer signs in to its AI providers itself, not through Switch.');
}

/**
 * Setting switch-buddy up on this computer, on the dashboard's Setting up
 * switch-buddy page as it sets buddy up on a device of the person's own:
 * this computer gets ready, its provider, signed in here, is checked, and
 * buddy is made; buddy says so, then its chat opens (`onCreated`). A provider
 * this computer no longer has signed in goes back to the providers with why
 * (`onRefused`).
 *
 * A computer that does not run agents for the workspace yet is turned on
 * here, without asking again: the person chose to run buddy on it. Turning
 * it on failing is said, with Try again, which turns it on again.
 *
 * A provider whose check has not come back is waited on as long as a cloud
 * box's: after that buddy is made anyway, and Switch says if it cannot be.
 */
export function LocalBuddySettingUp({
  serverId,
  workspaceId,
  thisComputer,
  provider,
  onRefused,
  onBack,
  onCreated,
}: {
  serverId: string;
  workspaceId: string;
  thisComputer: { state: ThisComputer; retry: () => void; turnOn: () => Promise<void> };
  provider: AgentProviderId;
  onRefused: (reason: string) => void;
  onBack: () => void;
  onCreated: (agent: { agentId: string; name: string }) => void;
}) {
  const computer = thisComputer.state;
  const { turnOn } = thisComputer;
  useEffect(() => {
    if (computer.kind !== 'off') return;
    reportBuddyStep('computer_turned_on', provider, serverId);
    void turnOn();
  }, [computer.kind, turnOn, provider, serverId]);
  const machine = computer.kind === 'ready' ? computer.machine : null;
  const providerName = providerDisplayName(provider) ?? provider;
  const [reported] = buddyProviders([{ id: provider, name: providerName }], machine);
  const unchecked = machine !== null && reported!.state === 'checking';
  const outOfPatience = useHeldFor(unchecked, BOX_PROVIDERS_PATIENCE_MS, 0);
  const up = machine !== null && (!unchecked || outOfPatience);
  const providerReady = reported!.state === 'ready' || (unchecked && outOfPatience);

  const setup = useBuddySetup({
    device: { up, providerReady, loginProblem: null },
    host: {
      give: noLoginHere,
      outcome: noLoginHere,
      browser: { start: noLoginHere, read: noLoginHere, sendCode: noLoginHere, openPage: null },
      create: () => {
        if (machine === null)
          throw new Error('This computer is not ready to run switch-buddy yet.');
        return createBuddy({
          serverId,
          workspaceId,
          machineId: machine.id,
          provider,
          person: buddyPerson(serverId),
        });
      },
      refresh: thisComputer.retry,
      failureText,
    },
    login: null,
    providerName,
    deviceName: DEVICE,
    onRefused,
    onCreated: (agent, shown) => void shown.then(() => onCreated(agent)),
    onStep: (step) => {
      const action = REPORTED[step];
      if (action) reportBuddyStep(action, provider, serverId);
    },
  });

  const deviceError = computer.kind === 'failed' ? computer.error : null;
  const takingLong = !deviceError && !setup.error && setup.long;

  return (
    <SettingUpScreen
      Frame={GetStartedWindowFrame}
      done={setup.done}
      leaving={false}
      lines={buddySetupLines({
        done: setup.done,
        deviceName: DEVICE,
        providerName,
        account: providerName,
        signIn: null,
        waitingToStart: false,
        takingLong,
      })}
      stages={buddySetupStages({
        deviceLabel: 'Getting your device ready',
        providerName,
        stage: setup.stage,
      })}
      note={
        computer.kind === 'starting' ? 'Getting this computer ready to run switch-buddy…' : null
      }
      actions={
        setup.creating || setup.done ? null : (
          <>
            <Button
              variant="outline"
              onClick={() => {
                reportBuddyStep('back', provider, serverId);
                onBack();
              }}
            >
              Back
            </Button>
            {deviceError ? (
              <Button
                onClick={() => {
                  reportBuddyStep('computer_retry', provider, serverId);
                  thisComputer.retry();
                }}
              >
                Try again
              </Button>
            ) : setup.error ? (
              <Button onClick={setup.tryAgain}>Try again</Button>
            ) : null}
          </>
        )
      }
    >
      {deviceError && <GetStartedAlert>{deviceError}</GetStartedAlert>}
      {setup.error && <GetStartedAlert>{setup.error}</GetStartedAlert>}
    </SettingUpScreen>
  );
}
