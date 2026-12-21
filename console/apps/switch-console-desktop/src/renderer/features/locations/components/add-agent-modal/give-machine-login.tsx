import { GiveBoxModelLogin } from '@switch-console/chat-ui/components/box-model-logins';
import { GiveMachineLogin as GiveLogin } from '@switch-console/chat-ui/components/give-machine-login';
import type { BrowserSignInHost } from '@switch-console/chat-ui/contracts/machine-logins';
import { browserSignInAccount } from '@switch-console/chat-ui/model/buddy-setup';
import type { ModelProvider } from '@switch-console/chat-ui/model/model-key-login';
import {
  browserSignInOffer,
  fixedVertexRegion,
  type LoginKind,
  type LoginKindOption,
  modelKeyOn,
  providerLoginKinds,
} from '@switch-console/chat-ui/model/provider-catalogue';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleAlert, KeyRound, ShieldAlert, ShieldCheck } from 'lucide-react';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { openExternalUrl } from '@renderer/lib/open-external';
import type { FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import type { MachineSealingKey, OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  providerDisplayName,
  providerSupportOnMachine,
} from '@shared/core/providers/agent-provider-registry';

function Fingerprint({ value }: { value: string }) {
  return <code className="font-mono text-[11px] text-foreground">{value}</code>;
}

/**
 * Where the login goes: the fingerprint of the key it is sealed to, and why
 * Console takes that key for the machine's. A key Switch changed since the
 * first login is shown beside the old one, and sealed to only once trusted.
 */
export function SealingKeyNote({
  machineName,
  cloud,
  sealingKey,
  error,
  trusting,
  trustError,
  onTrust,
}: {
  machineName: string;
  /** A Switch Cloud machine, which its owner cannot open a terminal on to read its key. */
  cloud: boolean;
  sealingKey: MachineSealingKey | undefined;
  error: unknown;
  trusting: boolean;
  trustError: unknown;
  onTrust: (fingerprint: string) => void;
}) {
  if (error)
    return (
      <p className="flex items-start gap-2 text-xs" role="alert">
        <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
        {failureText(error, `Could not look up ${machineName}’s key.`)}
      </p>
    );
  if (!sealingKey)
    return (
      <p className="flex items-center gap-2 text-xs text-foreground-muted" role="status">
        <Spinner className="size-3.5" />
        Looking up {machineName}’s key…
      </p>
    );
  switch (sealingKey.state) {
    case 'verified':
      return (
        <p className="flex items-start gap-2 text-xs text-foreground-muted" role="note">
          <ShieldCheck className="mt-0.5 size-3.5 shrink-0 text-emerald-500" />
          <span>
            Sealed to {machineName}’s key <Fingerprint value={sealingKey.fingerprint} />
            {sealingKey.source === 'machine'
              ? ', read from the machine itself.'
              : ', the one Console sealed its first login to.'}
          </span>
        </p>
      );
    case 'first-use':
      return (
        <p className="flex items-start gap-2 text-xs text-foreground-muted" role="note">
          <KeyRound className="mt-0.5 size-3.5 shrink-0" />
          <span>
            Sealed to the key Switch reports for {machineName}:{' '}
            <Fingerprint value={sealingKey.fingerprint} />. Console remembers it and refuses
            another.
            {cloud ? (
              ' Only that machine can open the login; Switch Cloud only passes it on.'
            ) : (
              <>
                {' '}
                To be sure it is the machine’s, compare it with the login key{' '}
                <code>switch-agent-controller status</code> shows there.
              </>
            )}
          </span>
        </p>
      );
    case 'changed':
      return (
        <div className="space-y-2 rounded-md border border-amber-500/40 p-2 text-xs" role="alert">
          <p className="flex items-start gap-2">
            <ShieldAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
            <span>
              {machineName}’s key changed. Console sealed its logins to{' '}
              <Fingerprint value={sealingKey.previousFingerprint} />, and Switch now sends{' '}
              <Fingerprint value={sealingKey.fingerprint} />. A machine keeps its key until it is
              enrolled again, which makes it a new machine, so whoever runs the server may be trying
              to read the login.
              {cloud ? (
                ' A cloud machine gets a new key when Switch Cloud replaces it. Trust it if you restarted or replaced this machine; otherwise ask Switch support first.'
              ) : (
                <>
                  {' '}
                  Compare the new key with <code>switch-agent-controller status</code> on the
                  machine before trusting it.
                </>
              )}
            </span>
          </p>
          {trustError ? (
            <p className="text-foreground-muted">
              {failureText(trustError, 'Could not trust the new key.')}
            </p>
          ) : null}
          <div className="flex justify-end">
            <Button
              variant="outline"
              size="sm"
              disabled={trusting}
              onClick={() => onTrust(sealingKey.fingerprint)}
            >
              Trust the new key
            </Button>
          </div>
        </div>
      );
    case 'refused':
      return (
        <p className="flex items-start gap-2 text-xs" role="alert">
          <ShieldAlert className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
          {sealingKey.reason}
        </p>
      );
  }
}

/**
 * The ways Console can give `machine` a login for `provider`: signing in
 * through a browser on the machine first, where its controller can, then
 * what is pasted or read from this computer. `browserNote` says to update a
 * machine whose controller is all that stands in the way of a browser sign-in.
 * A server too old to say whether the machine can is offered neither: the
 * machine may be current, and updating it would not help.
 */
export function machineLoginKinds(
  machine: Pick<OwnedMachine, 'cloud' | 'browserSignIn' | 'antigravityVertex'>,
  provider: AgentProviderId,
  /** The server's flags: a provider it does not offer is given nothing from here (`providerSupportOn`). */
  flags: FeatureFlags
): { kinds: LoginKindOption[]; browserNote: string | null } {
  const support = providerSupportOnMachine(machine, provider, flags);
  const { kind: browser, note } =
    machine.browserSignIn === null
      ? { kind: null, note: null }
      : browserSignInOffer(support, machine.cloud, machine.browserSignIn);
  const pasted = providerLoginKinds(support, true, machine.cloud);
  return { kinds: browser ? [browser, ...pasted] : pasted, browserNote: note };
}

/**
 * `kinds` with Vertex AI first, for someone whose Claude Code on this
 * computer runs on Vertex: their company has them on Claude through Google
 * Cloud, so Anthropic's own sign-in page would turn them away.
 */
export function vertexFirst(kinds: LoginKindOption[]): LoginKindOption[] {
  const vertex = kinds.find((kind) => kind.value === 'vertex');
  return vertex ? [vertex, ...kinds.filter((kind) => kind !== vertex)] : kinds;
}

/**
 * Runs a browser sign-in for `provider` on the machine, through Switch: the
 * machine signs in and keeps the login, and Console opens the page it names
 * in the system browser. Console's window opens no tabs, and a link it
 * follows goes through a confirmation that would close the dialog this runs in.
 */
export function browserSignInHost(
  serverId: string,
  machine: OwnedMachine,
  provider: AgentProviderId
): BrowserSignInHost {
  return {
    start: async (options) =>
      (
        await rpc.managedAgents.startMachineBrowserSignIn({
          serverId,
          machineId: machine.id,
          provider,
          ...(options?.kiro ? { kiro: options.kiro } : {}),
        })
      ).operationId,
    read: (operationId) =>
      rpc.managedAgents.machineBrowserSignIn({ serverId, machineId: machine.id, operationId }),
    sendCode: (operationId, code) =>
      rpc.managedAgents.sendMachineSignInCode({ serverId, operationId, code }),
    openPage: (url) => void openExternalUrl(url, 'Could not open the sign-in page'),
  };
}

/** `host`, starting its browser sign-in only once `ready` lets it. */
function readyFirst(host: BrowserSignInHost, ready: () => Promise<void>): BrowserSignInHost {
  return {
    ...host,
    start: async (options) => {
      await ready();
      return host.start(options);
    },
  };
}

/**
 * Gives a machine a provider login, on demand: sealed in Console to the
 * machine's own key (read from it, or the one Console pinned the first time),
 * so the server only relays it, and taken up by the machine at once; or
 * signed in through a browser on the machine itself, where it can. Says
 * whether the provider signs in with it there.
 */
export function GiveMachineLogin({
  serverId,
  machine,
  provider,
  onClose,
  ready,
  only = null,
}: {
  serverId: string;
  machine: OwnedMachine;
  provider: AgentProviderId;
  onClose: () => void;
  /** Awaited before anything is sent to the machine: Switch Cloud stopped is started first, after asking. */
  ready: () => Promise<void>;
  /** The kinds of login to offer of those the machine can be given, as the key form offers only keys; null for all. */
  only?: readonly LoginKind[] | null;
}) {
  const flags = useFeatureFlags(serverId);
  const { sealTo, sealing, keyMayHaveChanged } = useMachineSealing(serverId, machine);
  // Only Claude's order depends on it; the dialog waits for it so the first login it picks stays put.
  const claudeOnVertex = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, 'local-claude-vertex'],
    queryFn: () => rpc.managedAgents.localClaudeUsesVertex(),
    enabled: provider === 'claude',
  });
  if (provider === 'claude' && claudeOnVertex.isPending)
    return (
      <p className="flex items-center gap-2 text-xs text-foreground-muted" role="status">
        <Spinner className="size-3.5" />
        Checking how Claude signs in on this computer…
      </p>
    );
  const offered = machineLoginKinds(machine, provider, flags);
  const allowed = only ? offered.kinds.filter((kind) => only.includes(kind.value)) : offered.kinds;
  const kinds = claudeOnVertex.data === true ? vertexFirst(allowed) : allowed;
  const { browserNote } = offered;

  return (
    <GiveLogin
      machineName={machine.name}
      provider={provider}
      providerName={providerDisplayName(provider) ?? provider}
      account={browserSignInAccount(
        providerSupportOnMachine(machine, provider, flags),
        providerDisplayName(provider) ?? provider
      )}
      kinds={kinds}
      modelKey={modelKeyOn(providerSupportOnMachine(machine, provider, flags), machine.cloud)}
      vertexRegion={fixedVertexRegion(provider, machine.cloud)}
      thisComputer
      browser={
        kinds.some((kind) => kind.value === 'browser')
          ? readyFirst(browserSignInHost(serverId, machine, provider), ready)
          : null
      }
      browserNote={browserNote}
      queryKey={[MANAGED_AGENTS_KEY, serverId]}
      give={async (login) => {
        if (sealTo === null) throw new Error(`There is no key to seal ${machine.name}’s login to.`);
        await ready();
        try {
          return (
            await rpc.managedAgents.giveMachineLogin({
              serverId,
              machineId: machine.id,
              provider,
              login,
              fingerprint: sealTo,
            })
          ).operationId;
        } catch (error) {
          keyMayHaveChanged();
          throw error;
        }
      }}
      outcome={(operationId) =>
        rpc.managedAgents.machineLoginOutcome({ serverId, machineId: machine.id, operationId })
      }
      withdraw={() =>
        rpc.managedAgents.removeMachineLogin({ serverId, machineId: machine.id, provider })
      }
      failureText={failureText}
      sealing={sealing}
      onClose={onClose}
    />
  );
}

/**
 * The key a login for `machine` is sealed to, and the note saying so: the
 * key read from the machine, or the one Console pinned the first time, and
 * a changed one only once the person trusts it. `keyMayHaveChanged` reads it
 * again after a refusal, which may be a key changed since it was shown.
 */
function useMachineSealing(serverId: string, machine: OwnedMachine) {
  const queryClient = useQueryClient();
  const sealingKeyQueryKey = [MANAGED_AGENTS_KEY, serverId, 'sealing-key', machine.id];
  const sealingKey = useQuery({
    queryKey: sealingKeyQueryKey,
    queryFn: () => rpc.managedAgents.machineSealingKey({ serverId, machineId: machine.id }),
    staleTime: 0,
  });
  const trust = useMutation({
    mutationFn: (fingerprint: string) =>
      rpc.managedAgents.trustMachineSealingKey({ serverId, machineId: machine.id, fingerprint }),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: sealingKeyQueryKey }),
  });
  const key = sealingKey.data;
  const sealTo =
    key && (key.state === 'verified' || key.state === 'first-use') ? key.fingerprint : null;
  return {
    sealTo,
    keyMayHaveChanged: () => void queryClient.invalidateQueries({ queryKey: sealingKeyQueryKey }),
    sealing: {
      ready: sealTo !== null,
      note: (
        <SealingKeyNote
          machineName={machine.name}
          cloud={machine.cloud}
          sealingKey={key}
          error={sealingKey.error}
          trusting={trust.isPending}
          trustError={trust.error}
          onTrust={(fingerprint) => trust.mutate(fingerprint)}
        />
      ),
    },
  };
}

/**
 * Gives a Switch Cloud box a model login of its own, for every provider
 * there that can use that model provider (`modelProviders`): sealed in
 * Console to the box's own key, as a provider login is, and taken up by the
 * box at once.
 */
export function GiveBoxModelLoginForm({
  serverId,
  machine,
  modelProviders,
  note,
  onClose,
  ready,
}: {
  serverId: string;
  machine: OwnedMachine;
  modelProviders: readonly ModelProvider[];
  /** Said after the form's hint (`boxModelLoginNote`). */
  note: string | null;
  onClose: () => void;
  /** Awaited before anything is sent to the box: Switch Cloud stopped is started first, after asking. */
  ready: () => Promise<void>;
}) {
  const { sealTo, sealing, keyMayHaveChanged } = useMachineSealing(serverId, machine);
  return (
    <GiveBoxModelLogin
      machineName={machine.name}
      modelProviders={modelProviders}
      note={note}
      queryKey={[MANAGED_AGENTS_KEY, serverId]}
      give={async (login) => {
        if (sealTo === null) throw new Error(`There is no key to seal ${machine.name}’s login to.`);
        await ready();
        try {
          return (
            await rpc.managedAgents.giveBoxModelLogin({
              serverId,
              machineId: machine.id,
              login,
              fingerprint: sealTo,
            })
          ).operationId;
        } catch (error) {
          keyMayHaveChanged();
          throw error;
        }
      }}
      outcome={(operationId) =>
        rpc.managedAgents.machineLoginOutcome({ serverId, machineId: machine.id, operationId })
      }
      withdraw={(modelProvider) =>
        rpc.managedAgents.removeBoxModelLogin({ serverId, machineId: machine.id, modelProvider })
      }
      failureText={failureText}
      sealing={sealing}
      onClose={onClose}
    />
  );
}
