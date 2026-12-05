import { BrowserSignInPanel } from '@switch-console/chat-ui/components/browser-sign-in';
import type { BuddyLogin } from '@switch-console/chat-ui/components/buddy-login-form';
import { SetupChecklist } from '@switch-console/chat-ui/components/setup-checklist';
import { buddySetupLines, buddySetupStages } from '@switch-console/chat-ui/model/buddy-setup';
import { type BuddySetupStep, useBuddySetup } from '@switch-console/chat-ui/model/use-buddy-setup';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleAlert } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import {
  browserSignInHost,
  SealingKeyNote,
} from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents-key';
import { FirstRunFrame } from '@renderer/features/onboarding/first-run-frame';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import {
  type AgentProviderId,
  providerDisplayName,
} from '@shared/core/providers/agent-provider-registry';
import { buddyPerson } from './buddy-person';
import { reportBuddyStep } from './buddy-telemetry';
import { BOX_PROVIDERS_PATIENCE_MS, cloudBoxNames, useHeldFor } from './cloud-buddy-start';
import { createBuddy } from './create-buddy';
import type { CloudBuddyMachine } from './use-cloud-buddy-machine';

/** What setting up reports, as the steps Meet switch-buddy already counts. */
const REPORTED: Partial<Record<BuddySetupStep, 'sign_in_succeeded' | 'sign_in_failed'>> = {
  login_given: 'sign_in_succeeded',
  login_failed: 'sign_in_failed',
};

function Alert({ children }: { children: ReactNode }) {
  return (
    <p role="alert" className="flex items-start justify-center gap-2 text-sm text-destructive">
      <CircleAlert className="mt-0.5 size-4 shrink-0" />
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </p>
  );
}

/**
 * Setting switch-buddy up on the person's cloud box, as the web dashboard's
 * Get started does, in buddy's own frame: the box gets ready (the wait
 * Meet switch-buddy already started), takes the login held for it, sealed
 * here to the box's own key, or runs the browser sign-in picked, and buddy is
 * made there; buddy says so, then its chat opens (`onCreated`). A login the
 * box turns down, or a key Console will not seal to, goes back to the
 * providers with why (`onRefused`).
 */
export function CloudBuddySettingUp({
  serverId,
  workspaceId,
  switchCloud,
  cloud,
  provider,
  login,
  onRefused,
  onBack,
  onCreated,
}: {
  serverId: string;
  workspaceId: string;
  switchCloud: boolean;
  cloud: { state: CloudBuddyMachine; retry: () => void; refresh: () => void };
  provider: AgentProviderId;
  /** What was given; null to use the sign-in the box already has. */
  login: BuddyLogin | null;
  onRefused: (reason: string) => void;
  onBack: () => void;
  onCreated: (agent: { agentId: string; name: string }) => void;
}) {
  const queryClient = useQueryClient();
  const { place } = cloudBoxNames(switchCloud);
  const providerName = providerDisplayName(provider) ?? provider;
  const { state } = cloud;
  const machine = state.kind === 'ready' ? state.machine : null;
  // A login pasted or picked is sealed to the box's key, which Console checks first.
  const sealed = login !== null && login !== 'browser';
  const sealingKeyQueryKey = [MANAGED_AGENTS_KEY, serverId, 'sealing-key', machine?.id ?? null];
  const sealingKey = useQuery({
    queryKey: sealingKeyQueryKey,
    queryFn: () => rpc.managedAgents.machineSealingKey({ serverId, machineId: machine!.id }),
    enabled: sealed && machine !== null,
    staleTime: 0,
  });
  const trust = useMutation({
    mutationFn: (fingerprint: string) =>
      rpc.managedAgents.trustMachineSealingKey({
        serverId,
        machineId: machine!.id,
        fingerprint,
      }),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: sealingKeyQueryKey }),
  });
  const key = sealingKey.data;
  const sealTo =
    key && (key.state === 'verified' || key.state === 'first-use') ? key.fingerprint : null;
  const up = machine !== null && (!sealed || sealTo !== null);
  const providerReady =
    machine?.providers.some((entry) => entry.provider === provider && entry.ready) ?? false;

  // A key Console will not seal to, or could not read, ends this login here.
  const refusedRef = useRef(onRefused);
  refusedRef.current = onRefused;
  const keyRefusal =
    key?.state === 'refused'
      ? key.reason
      : sealingKey.error
        ? failureText(sealingKey.error, `Could not look up ${place}’s key.`)
        : null;
  useEffect(() => {
    if (keyRefusal !== null) refusedRef.current(keyRefusal);
  }, [keyRefusal]);

  const requireBox = () => {
    if (machine === null) throw new Error(`${place} is not ready for a login yet.`);
    return machine;
  };
  const setup = useBuddySetup({
    device: { up, providerReady, loginProblem: null },
    host: {
      give: async (given) => {
        const box = requireBox();
        if (sealTo === null) throw new Error(`There is no key to seal ${place}’s login to.`);
        try {
          return (
            await rpc.managedAgents.giveMachineLogin({
              serverId,
              machineId: box.id,
              provider,
              login: given,
              fingerprint: sealTo,
            })
          ).operationId;
        } catch (error) {
          // A refusal may be a key that changed since it was read.
          void queryClient.invalidateQueries({ queryKey: sealingKeyQueryKey });
          throw error;
        }
      },
      outcome: (operationId) =>
        rpc.managedAgents.machineLoginOutcome({
          serverId,
          machineId: requireBox().id,
          operationId,
        }),
      browser: {
        start: () => browserSignInHost(serverId, requireBox(), provider).start(),
        read: (id) => browserSignInHost(serverId, requireBox(), provider).read(id),
        sendCode: (id, code) =>
          browserSignInHost(serverId, requireBox(), provider).sendCode(id, code),
        openPage: (url) => browserSignInHost(serverId, requireBox(), provider).openPage?.(url),
      },
      create: () =>
        createBuddy({
          serverId,
          workspaceId,
          machineId: requireBox().id,
          provider,
          person: buddyPerson(serverId),
        }),
      refresh: cloud.refresh,
      failureText,
    },
    login,
    providerName,
    deviceName: place,
    onRefused,
    onCreated: (agent, shown) => void shown.then(() => onCreated(agent)),
    onStep: (step) => {
      const action = REPORTED[step];
      if (action) reportBuddyStep(action, provider, serverId);
    },
  });

  // A box that is up but has not said which providers it has, for a while.
  const [waits, setWaits] = useState(0);
  const unreported = useHeldFor(
    machine !== null && machine.providers.length === 0 && !providerReady,
    BOX_PROVIDERS_PATIENCE_MS,
    waits
  );

  const deviceError =
    state.kind === 'failed' ? state.error : state.kind === 'full' ? state.notice.line : null;
  const retryable = state.kind === 'failed' && state.retryable;
  const waitingToStart = !deviceError && !setup.error && login === 'browser' && !up;
  const takingLong = !deviceError && !setup.error && !waitingToStart && setup.long;
  const lines = buddySetupLines({
    done: setup.done,
    deviceName: place,
    providerName,
    signingIn: setup.signIn !== null,
    waitingToStart,
    takingLong,
  });

  return (
    <FirstRunFrame
      step={setup.done ? 'buddy-ready' : 'buddy-setup'}
      title="Setting up switch-buddy"
      lines={lines}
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
            {deviceError && retryable ? (
              <Button onClick={cloud.retry}>Try again</Button>
            ) : setup.error ? (
              <Button onClick={setup.tryAgain}>Try again</Button>
            ) : unreported ? (
              <Button
                onClick={() => {
                  setWaits((count) => count + 1);
                  cloud.refresh();
                }}
              >
                Try again
              </Button>
            ) : null}
          </>
        )
      }
    >
      {setup.done ? null : (
        <div className="flex flex-col gap-5">
          <SetupChecklist
            title="Setting up switch-buddy…"
            showTitle={false}
            stages={buddySetupStages({
              deviceLabel: `Getting ${place} ready`,
              providerName,
              stage: setup.stage,
            })}
            note={state.kind === 'starting' ? state.line : null}
          />
          {setup.signIn !== null && machine !== null && (
            <div className="border-t border-black/10 pt-5 emdark:border-white/10">
              <BrowserSignInPanel
                machineName={place}
                provider={provider}
                providerName={providerName}
                state={setup.signIn.state}
                sendCode={(code) =>
                  rpc.managedAgents.sendMachineSignInCode({
                    serverId,
                    operationId: setup.signIn!.id,
                    code,
                  })
                }
                openPage={browserSignInHost(serverId, machine, provider).openPage}
                failureText={failureText}
                centered
              />
            </div>
          )}
          {sealed && machine !== null && key?.state === 'changed' && (
            <SealingKeyNote
              machineName={place}
              cloud={machine.cloud}
              sealingKey={key}
              error={sealingKey.error}
              trusting={trust.isPending}
              trustError={trust.error}
              onTrust={(fingerprint) => trust.mutate(fingerprint)}
            />
          )}
          {deviceError && <Alert>{deviceError}</Alert>}
          {setup.error && <Alert>{setup.error}</Alert>}
          {unreported && !deviceError && !setup.error && (
            <Alert>
              {`${place.charAt(0).toUpperCase()}${place.slice(1)} is online but has not said which AI providers it has. It may still be starting them.`}
            </Alert>
          )}
        </div>
      )}
    </FirstRunFrame>
  );
}
