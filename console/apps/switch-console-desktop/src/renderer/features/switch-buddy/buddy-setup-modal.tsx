import type { BuddyLogin } from '@switch-console/chat-ui/components/buddy-login-form';
import type { BuddyLoginFailure } from '@switch-console/chat-ui/components/buddy-provider-choice';
import { GetStartedAlert, GetStartedLimit } from '@switch-console/chat-ui/components/get-started';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useState } from 'react';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import { RunPlaceSwitch } from '@renderer/features/locations/components/run-place-switch';
import type { RunPlace } from '@renderer/features/locations/run-place';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import type { AgentProviderId } from '@shared/core/providers/agent-provider-registry';
import { buddyPlacement, buddyWhere } from './buddy-placement';
import { CloudBuddySettingUp } from './cloud-buddy-setting-up';
import { cloudBoxNames, CloudProviderChoice } from './cloud-buddy-start';
import { DialogGetStartedFrame } from './dialog-get-started-frame';
import { ProviderSetup } from './provider-setup';
import { type BuddyStartHere, useBuddyStartHere } from './use-buddy-start-here';
import { useCloudBuddyMachine } from './use-cloud-buddy-machine';
import { useThisComputer } from './use-this-computer';

type Args = {
  serverId: string;
  workspaceId: string;
  /**
   * A provider the person already chose to start with on this computer, from
   * "Start switch-buddy with …": started as soon as it is ready here. Null to
   * have them pick where it runs and its provider.
   */
  startWith: string | null;
};

/** On the cloud box: picking its provider, or setting buddy up there with the one picked. */
type CloudPage =
  | { kind: 'providers'; failure: BuddyLoginFailure | null }
  | { kind: 'setting-up'; provider: AgentProviderId; login: BuddyLogin | null };

/** Whether a provider is ready here, as the location switch's default goes by it. */
function readyHereFrom(start: BuddyStartHere): boolean | null {
  return start.kind === 'checking' ? null : start.kind === 'ready';
}

/**
 * Connect an AI provider to switch-buddy, from its chat or Home, after
 * skipping it in onboarding; or start it with a provider already signed in
 * here (`startWith`), in which case the person has nothing more to click.
 *
 * Where the server offers a cloud box, the providers come under the location
 * switch, as in Meet switch-buddy: This computer, or the box, starting on the
 * place with a provider ready. On the box, buddy is set up in this dialog
 * with Meet switch-buddy's own pages.
 */
export function BuddySetupModal({
  serverId,
  workspaceId,
  startWith,
  onSuccess,
  onClose,
}: Args & BaseModalProps<{ agentId: string; name: string }>) {
  const thisComputer = useThisComputer(serverId, workspaceId);
  const flags = useFeatureFlags(serverId);
  const names = cloudBoxNames(flags.switch_cloud);
  const cloudOffered = startWith === null && flags.hosted_agents;
  const cloudMachines = useCloudMachines(cloudOffered ? serverId : null);
  const [placedInCloud, setPlacedInCloud] = useState(false);
  const placement = buddyPlacement({
    cloudOffered,
    cloudMachines: cloudMachines.data,
    error: cloudMachines.error,
    placedInCloud,
  });
  if (placement.kind === 'cloud' && !placedInCloud) setPlacedInCloud(true);

  // The default is decided once, on what was first known here: it must not
  // move under the person as a provider here finishes signing in.
  const start = useBuddyStartHere(serverId, cloudOffered);
  const [firstReadyHere, setFirstReadyHere] = useState<boolean | null>(null);
  const readyNow = readyHereFrom(start);
  if (firstReadyHere === null && readyNow !== null) setFirstReadyHere(readyNow);
  const [chosen, setChosen] = useState<RunPlace | null>(null);
  const where = buddyWhere({ placement, chosen, readyHere: firstReadyHere });

  const cloud = useCloudBuddyMachine({ serverId, workspaceId, enabled: where.kind === 'cloud' });
  const [cloudPage, setCloudPage] = useState<CloudPage>({ kind: 'providers', failure: null });

  const settingUp = where.kind === 'cloud' && cloudPage.kind === 'setting-up';
  const switchable = where.kind === 'unknown' || (where.kind !== 'checking' && where.switchable);
  const placeSwitch =
    switchable && !settingUp ? (
      <RunPlaceSwitch
        value={where.kind === 'local' ? 'local' : 'cloud'}
        onChange={(place) => {
          setChosen(place);
          setCloudPage({ kind: 'providers', failure: null });
        }}
        cloudName={names.label}
      />
    ) : null;

  const body = () => {
    if (where.kind === 'checking')
      return (
        <div className="flex justify-center py-8">
          <Spinner className="size-4" />
        </div>
      );
    if (where.kind === 'unknown')
      return (
        <div className="flex flex-col items-center gap-3">
          <GetStartedAlert>
            {failureText(
              where.error,
              'Could not check whether switch-buddy can run on a cloud box for you.'
            )}
          </GetStartedAlert>
          <Button variant="outline" onClick={() => void cloudMachines.refetch()}>
            Try again
          </Button>
        </div>
      );
    if (where.kind === 'local')
      return (
        <ProviderSetup
          serverId={serverId}
          workspaceId={workspaceId}
          onCreated={onSuccess}
          handOff={null}
          thisComputer={thisComputer}
          startWith={startWith}
        />
      );
    if (cloudPage.kind === 'setting-up')
      return (
        <CloudBuddySettingUp
          Frame={DialogGetStartedFrame}
          serverId={serverId}
          workspaceId={workspaceId}
          switchCloud={flags.switch_cloud}
          cloud={cloud}
          provider={cloudPage.provider}
          login={cloudPage.login}
          onRefused={(reason) =>
            setCloudPage({
              kind: 'providers',
              failure: { provider: cloudPage.provider, reason },
            })
          }
          onBack={() => setCloudPage({ kind: 'providers', failure: null })}
          onCreated={onSuccess}
        />
      );
    if (cloud.state.kind === 'full')
      return <GetStartedLimit title={cloud.state.notice.title} line={cloud.state.notice.line} />;
    const { state } = cloud;
    return (
      <div className="flex flex-col gap-3">
        <CloudProviderChoice
          serverId={serverId}
          switchCloud={flags.switch_cloud}
          state={state}
          failure={cloudPage.failure}
          hint={null}
          onStart={(provider, login) => setCloudPage({ kind: 'setting-up', provider, login })}
        />
        {state.kind === 'failed' && state.retryable && (
          <div className="flex justify-center">
            <Button variant="outline" onClick={cloud.retry}>
              Try again
            </Button>
          </div>
        )}
      </div>
    );
  };

  return (
    <>
      <DialogHeader>
        <DialogTitle>
          {startWith === null ? 'Connect an AI provider to switch-buddy' : 'Start switch-buddy'}
        </DialogTitle>
      </DialogHeader>
      <DialogContentArea className="flex flex-col gap-4 pt-0">
        {placeSwitch}
        {body()}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          Not now
        </Button>
      </DialogFooter>
    </>
  );
}
