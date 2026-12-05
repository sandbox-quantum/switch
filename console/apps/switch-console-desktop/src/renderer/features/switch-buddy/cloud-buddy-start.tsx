import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { CircleAlert } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { MachineProviderPicker } from '@renderer/features/locations/components/add-agent-modal/machine-provider-picker';
import { useAppSettingsKey } from '@renderer/features/settings/use-app-settings-key';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  offeredAgentProviders,
  providerDisplayName,
} from '@shared/core/providers/agent-provider-registry';
import { buddyProviders, startButtons } from './buddy-providers';
import { StartChoices } from './start-choices';
import type { CloudBuddyMachine } from './use-cloud-buddy-machine';

/**
 * Meet switch-buddy's choices on Switch Cloud: the buddy goes on the person's
 * cloud box. While the box gets ready the page says how far it is; once it
 * is up, a provider already signed in there starts the buddy outright, and
 * any other is given its own sign-in first (the box cannot see the sign-ins
 * on this computer), through the same login hand-off the new agent form uses.
 */
export function CloudBuddyStart({
  serverId,
  state,
  starting,
  onRetry,
  onStart,
  onSetupOpened,
  onSkip,
}: {
  serverId: string;
  state: CloudBuddyMachine;
  /** The provider the buddy is being made with, or null. */
  starting: string | null;
  onRetry: () => void;
  onStart: (providerId: string) => void;
  /** The person asked for providers other than those already signed in on the box. */
  onSetupOpened: () => void;
  onSkip: () => void;
}) {
  if (state.kind === 'starting')
    return (
      <section className="flex flex-col gap-2 rounded-2xl bg-foreground/[0.04] p-3 emdark:bg-background-2/60">
        <p role="status" className="flex items-center gap-2 text-sm text-foreground">
          <Spinner className="size-3.5" />
          {state.line}
        </p>
        <p className="text-xs text-foreground-muted">
          switch-buddy runs on your own Switch Cloud box, not on this computer. The first start can
          take a few minutes.
        </p>
      </section>
    );
  if (state.kind === 'full')
    return (
      <p role="status" className="text-sm text-foreground">
        <strong className="block">{state.notice.title}</strong>
        {state.notice.line} You can still run switch-buddy on this computer.
      </p>
    );
  if (state.kind === 'failed')
    return (
      <div className="flex flex-col items-start gap-2">
        <p role="alert" className="flex items-start gap-2 text-sm text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>{state.error}</span>
        </p>
        {state.retryable && (
          <Button variant="outline" size="sm" onClick={onRetry}>
            Try again
          </Button>
        )}
      </div>
    );
  return (
    <CloudBoxChoices
      serverId={serverId}
      machine={state.machine}
      starting={starting}
      onStart={onStart}
      onSetupOpened={onSetupOpened}
      onSkip={onSkip}
    />
  );
}

/**
 * The box is up. Until it has reported its providers the choices wait; then
 * they settle once, as on this computer: the providers signed in there as
 * tiles, or, with none, the provider picker straight away.
 */
function CloudBoxChoices({
  serverId,
  machine,
  starting,
  onStart,
  onSetupOpened,
  onSkip,
}: {
  serverId: string;
  machine: OwnedMachine;
  starting: string | null;
  onStart: (providerId: string) => void;
  onSetupOpened: () => void;
  onSkip: () => void;
}) {
  const flags = useFeatureFlags(serverId);
  const reported = machine.providers.length > 0;
  const ready = useMemo(
    () => startButtons(buddyProviders(offeredAgentProviders(flags), machine), true) ?? [],
    [flags, machine]
  );
  const [tiles, setTiles] = useState<{ id: string; name: string }[] | null>(null);
  useEffect(() => {
    if (reported && tiles === null) setTiles(ready.map(({ id, name }) => ({ id, name })));
  }, [reported, tiles, ready]);
  const [picking, setPicking] = useState(false);

  if (tiles === null)
    return (
      <StartChoices
        checking
        ready={[]}
        readyTag="Signed in on Switch Cloud"
        starting={starting}
        onStart={onStart}
        onSetUp={() => {}}
        onSkip={onSkip}
      />
    );
  if (tiles.length > 0 && !picking)
    return (
      <StartChoices
        checking={false}
        ready={tiles}
        readyTag="Signed in on Switch Cloud"
        starting={starting}
        onStart={onStart}
        onSetUp={() => {
          onSetupOpened();
          setPicking(true);
        }}
        onSkip={onSkip}
      />
    );
  return (
    <CloudProviderPicker
      serverId={serverId}
      machine={machine}
      starting={starting}
      onStart={onStart}
      onBack={tiles.length > 0 ? () => setPicking(false) : null}
      onSkip={onSkip}
    />
  );
}

/**
 * Every provider the server offers, as the box reports it, with the box's
 * own sign-in for one installed there but not signed in; the buddy starts
 * with the one picked once the box says it is signed in.
 */
function CloudProviderPicker({
  serverId,
  machine,
  starting,
  onStart,
  onBack,
  onSkip,
}: {
  serverId: string;
  machine: OwnedMachine;
  starting: string | null;
  onStart: (providerId: string) => void;
  /** Back to the providers already signed in there, when there are some. */
  onBack: (() => void) | null;
  onSkip: () => void;
}) {
  const [picked, setPicked] = useState<AgentProviderId | null>(null);
  const { value: defaultAgent } = useAppSettingsKey('defaultAgent');
  const signedIn =
    picked !== null &&
    machine.providers.some((provider) => provider.provider === picked && provider.ready);
  const busy = starting !== null;
  const name = picked === null ? null : (providerDisplayName(picked) ?? picked);

  return (
    <section
      aria-label="Pick an AI provider for switch-buddy"
      className="flex flex-col gap-3 rounded-2xl bg-foreground/[0.04] p-3 emdark:bg-background-2/60"
    >
      <div className="space-y-1 px-1">
        <p className="text-sm font-medium text-foreground">Pick an AI provider for switch-buddy</p>
        <p className="text-xs text-foreground-muted">
          Your cloud box can’t use the sign-ins on this computer, so sign in for it here.
        </p>
      </div>
      <MachineProviderPicker
        serverId={serverId}
        machine={machine}
        value={picked}
        onChange={setPicked}
        defaultAgent={defaultAgent}
      />
      <div className="flex flex-wrap items-center gap-2">
        <Button disabled={!signedIn || busy} onClick={() => picked && onStart(picked)}>
          {busy && <Spinner className="size-3.5" />}
          {busy
            ? 'Creating switch-buddy…'
            : name && signedIn
              ? `Start switch-buddy with ${name}`
              : 'Start switch-buddy'}
        </Button>
        {onBack && (
          <Button variant="outline" onClick={onBack} disabled={busy}>
            Back
          </Button>
        )}
        <Button variant="ghost" onClick={onSkip} disabled={busy}>
          Skip for now
        </Button>
      </div>
    </section>
  );
}
