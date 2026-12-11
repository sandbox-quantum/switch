import { Button } from '@switch-console/chat-ui/primitives/button';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CheckCircle2, CircleAlert, KeyRound, Loader2, RefreshCw } from 'lucide-react';
import { useState } from 'react';
import {
  offersKeyForm,
  ThisComputerKeyForm,
} from '@renderer/features/machines/this-computer-key-form';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents';
import { ProviderConnectionStatus } from '@renderer/lib/components/provider-connection-status';
import { ReportedProviderLine } from '@renderer/lib/components/provider-status-row';
import { reportedHeadline } from '@renderer/lib/components/reported-provider';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { reprobeThisComputer } from '@renderer/lib/stores/use-agent-installation-statuses';
import {
  recheckThisComputer,
  useThisComputerReport,
} from '@renderer/lib/stores/use-this-computer-report';
import { getProvider, type AgentProviderId } from '@shared/core/providers/agent-provider-registry';
import { reportedProvider } from './this-computer-status';

/**
 * A provider's install and sign-in state on this computer, for Settings →
 * Agent providers. When this computer's agent controller reported it to
 * Switch, that report is shown, the same one switch-buddy and the New agent
 * form go by; otherwise Console's own check, as before.
 */
export function ThisComputerProviderStatus({
  providerId,
  compact = false,
}: {
  providerId: AgentProviderId;
  compact?: boolean;
}) {
  const queryClient = useQueryClient();
  const report = useThisComputerReport();
  // Console's own check too, so an install fixed in a terminal shows up below.
  const recheck = useMutation({
    mutationFn: () =>
      Promise.all([recheckThisComputer(queryClient), reprobeThisComputer(queryClient)]),
  });
  const reported = reportedProvider(report.data, providerId);
  // The key form comes with the server's `additional_agent_providers` flag (`offersKeyForm`).
  const flags = useFeatureFlags(report.data?.serverId ?? null);
  const keyForm = offersKeyForm(providerId, flags);

  // Neither check is shown until it is known whether there is a report, so
  // the line does not flip from one answer to the other.
  if (report.isPending) return <Checking compact={compact} />;
  if (!reported)
    return (
      <ProviderConnectionStatus providerId={providerId} sshHost={null} dir="" compact={compact} />
    );

  const checking = recheck.isPending || reported.problem === 'login not checked yet';
  const headline = recheck.isPending
    ? 'Checking installation and sign-in…'
    : reportedHeadline(reported);
  const Icon = checking ? Loader2 : reported.ready ? CheckCircle2 : CircleAlert;
  const tone = checking || reported.ready ? 'text-foreground-muted' : 'text-foreground-warning';
  if (compact) return <ReportedProviderLine reported={reported} checking={recheck.isPending} />;
  const provider = getProvider(providerId);
  return (
    <div className="rounded-lg border border-border bg-background-1 p-3 text-sm" role="status">
      <div className="flex items-center gap-2">
        <Icon className={`size-4 shrink-0 ${tone} ${checking ? 'animate-spin' : ''}`} />
        <span className="font-medium">
          {provider?.name ?? providerId} · {headline}
        </span>
        <Button
          className="ml-auto shrink-0"
          size="sm"
          variant="ghost"
          disabled={recheck.isPending}
          onClick={() => recheck.mutate()}
          aria-label="Recheck installation and sign-in"
        >
          <RefreshCw className={`size-3.5 ${recheck.isPending ? 'animate-spin' : ''}`} />
          Recheck
        </Button>
      </div>
      <p className="mt-1 text-xs text-foreground-muted">
        On this computer, as its agent controller reported it to Switch
      </p>
      {!recheck.isPending && reported.detail && (
        <p className="mt-2 text-foreground-muted">{reported.detail}</p>
      )}
      {!recheck.isPending &&
        !reported.ready &&
        reported.loginHelps &&
        provider &&
        reported.problem !== 'not installed' && (
          <>
            {keyForm && report.data && (
              <KeySignIn
                serverId={report.data.serverId}
                providerId={providerId}
                onDone={() => recheck.mutate()}
              />
            )}
            {/* None for Pi: its own sign-in offers a Claude subscription. */}
            {provider.loginCommand !== null && (
              <p className="mt-2 text-foreground-muted">
                {keyForm ? 'Or run ' : 'Run '}
                <code className="text-xs select-all">{provider.loginCommand}</code> in a terminal on
                this computer, then Recheck.
              </p>
            )}
          </>
        )}
    </div>
  );
}

/**
 * Signing a provider in on this computer with a key given to its agent
 * controller (`ThisComputerKeyForm`), behind a button: there is a controller
 * to give it to, as this computer reported the provider.
 */
function KeySignIn({
  serverId,
  providerId,
  onDone,
}: {
  serverId: string;
  providerId: AgentProviderId;
  onDone: () => void;
}) {
  const [open, setOpen] = useState(false);
  const machines = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, serverId, 'machines', 'key-sign-in'],
    queryFn: () => rpc.managedAgents.machines(serverId),
    enabled: open,
  });
  const machine = machines.data?.find((each) => each.local?.kind === 'this-computer') ?? null;
  if (!open)
    return (
      <Button className="mt-2" variant="outline" size="sm" onClick={() => setOpen(true)}>
        <KeyRound className="size-3.5" />
        Sign in with an API key
      </Button>
    );
  if (!machine)
    return (
      <p className="mt-2 flex items-center gap-2 text-xs text-foreground-muted" role="status">
        {machines.isPending ? (
          <>
            <Loader2 className="size-3.5 animate-spin" />
            Looking up this computer…
          </>
        ) : (
          'This computer does not run agents for the workspace yet, so it cannot be given a key.'
        )}
      </p>
    );
  return (
    <div className="mt-2">
      <ThisComputerKeyForm
        serverId={serverId}
        machine={machine}
        provider={providerId}
        onClose={() => {
          setOpen(false);
          onDone();
        }}
      />
    </div>
  );
}

function Checking({ compact }: { compact: boolean }) {
  const line = (
    <span className="inline-flex items-center gap-1.5 text-xs text-foreground-muted">
      <Loader2 className="size-3.5 animate-spin" />
      Checking installation and sign-in…
    </span>
  );
  if (compact) return line;
  return (
    <div className="rounded-lg border border-border bg-background-1 p-3 text-sm" role="status">
      {line}
    </div>
  );
}
