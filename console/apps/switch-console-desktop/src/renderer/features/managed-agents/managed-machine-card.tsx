import {
  MACHINE_REST_BADGE,
  type MachineRest,
  machineRestSentence,
} from '@switch-console/chat-ui/model/cloud-machine-state';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@switch-console/chat-ui/primitives/popover';
import { TONE_DOT } from '@switch-console/chat-ui/primitives/tone-pill';
import { ChevronDown, CircleAlert, Cloud, Laptop, Server } from 'lucide-react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { cn } from '@renderer/utils/utils';
import {
  isCloudMachine,
  type ManagedAgentView,
  type OwnedMachine,
} from '@shared/core/managed-agents/managed-agents';
import { machineProblem, machineTone, managedAgentState } from './managed-agent-state';
import { useMachineRest } from './use-machine-rest';

const DOT: Record<ReturnType<typeof machineTone>, string> = {
  ok: 'bg-green-500',
  problem: 'bg-red-500',
  idle: 'bg-foreground-muted',
};

/**
 * The machine a managed agent runs on, as a pill beside its provider, opening
 * onto a card: which machine, whether it is answering, what is wrong when
 * something is, and how the agent and the machine's providers are doing.
 */
export function ManagedMachinePill({
  agent,
  machines,
}: {
  agent: ManagedAgentView;
  machines: { data: OwnedMachine[] | null | undefined; error: unknown };
}) {
  const machine = machines.data?.find((candidate) => candidate.id === agent.machine?.id) ?? null;
  const rest = useMachineRest(agent);
  const tone = machineTone(agent, machine, rest);
  return (
    <Popover>
      <PopoverTrigger
        render={
          <button
            type="button"
            className="flex h-5 shrink-0 cursor-pointer items-center gap-1.5 rounded-full bg-background-tertiary px-2 text-[11px] text-foreground-muted hover:text-foreground"
          >
            <span aria-hidden className={cn('size-1.5 shrink-0 rounded-full', DOT[tone])} />
            {machine?.local?.kind === 'this-computer'
              ? 'on this computer'
              : agent.machine
                ? `on ${agent.machine.name}`
                : 'on no machine'}
            <ChevronDown className="size-3" />
          </button>
        }
      />
      <PopoverContent align="start" className="w-80 gap-3">
        <MachineCard
          agent={agent}
          machine={machine}
          rest={rest}
          machinesLoading={machines.data === undefined && !machines.error}
          machinesError={machines.error}
        />
      </PopoverContent>
    </Popover>
  );
}

function MachineCard({
  agent,
  machine,
  rest,
  machinesLoading,
  machinesError,
}: {
  agent: ManagedAgentView;
  machine: OwnedMachine | null;
  rest: MachineRest | null;
  machinesLoading: boolean;
  machinesError: unknown;
}) {
  const problem = machineProblem(agent, machine, rest);
  const state = managedAgentState(agent, rest);
  const Icon =
    machine?.local?.kind === 'this-computer'
      ? Laptop
      : agent.machine && isCloudMachine(agent.machine)
        ? Cloud
        : Server;
  const subtitle =
    machine?.local?.kind === 'this-computer'
      ? 'This computer'
      : machine?.local?.kind === 'ssh-host'
        ? `SSH host · ${machine.local.sshHost}`
        : (agent.machine?.kind ?? null);
  const readyProviders = machine?.providers.filter((entry) => entry.ready).length ?? 0;
  const showMove = useShowModal('agentPlacementModal');
  const { navigate } = useNavigate();
  const placedOn = agent.machine;
  return (
    <>
      <div className="flex items-start gap-3">
        <span className="flex size-8 shrink-0 items-center justify-center rounded-md border border-border">
          <Icon className="size-4 text-foreground-muted" />
        </span>
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="truncate font-mono font-semibold">
            {agent.machine?.name ?? 'No machine'}
          </span>
          {subtitle && <span className="text-xs text-foreground-muted">{subtitle}</span>}
        </div>
        {agent.machine && <MachineStatePill state={agent.machine.state} rest={rest} />}
      </div>
      {problem && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md bg-background-error px-3 py-2 text-foreground-error"
        >
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>{problem}</span>
        </div>
      )}
      {!problem && rest && agent.machine && agent.machine.state !== 'online' && (
        <p className="text-sm text-foreground-muted">
          {machineRestSentence(agent.machine.name, rest)}
        </p>
      )}
      <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-1.5 text-sm">
        <dt className="text-foreground-muted">Agent</dt>
        <dd className="min-w-0 truncate">{state.label}</dd>
        <dt className="text-foreground-muted">Providers</dt>
        <dd className="min-w-0">
          {machinesError
            ? failureText(machinesError, 'Your machines could not be listed.')
            : machinesLoading
              ? 'Loading…'
              : !machine
                ? 'Not listed among your machines'
                : machine.providers.length === 0
                  ? 'Not reported yet'
                  : `${readyProviders} of ${machine.providers.length} providers ready`}
        </dd>
      </dl>
      <div className="flex gap-2">
        <Button size="sm" variant="outline" onClick={() => showMove({ agent })}>
          Change device or AI provider…
        </Button>
        {placedOn && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() =>
              navigate('machine', {
                serverId: agent.serverId,
                machineId: placedOn.id,
                name: placedOn.name,
              })
            }
          >
            Open device
          </Button>
        )}
      </div>
    </>
  );
}

function MachineStatePill({
  state,
  rest,
}: {
  state: 'online' | 'offline' | 'unknown' | 'revoked';
  rest: MachineRest | null;
}) {
  if (state === 'revoked')
    return <span className="shrink-0 text-xs text-foreground-muted">Removed</span>;
  if (state !== 'online' && rest) {
    const badge = MACHINE_REST_BADGE[rest];
    return (
      <span
        title={badge.title}
        className={cn(
          'flex shrink-0 items-center gap-1.5 rounded-md px-1.5 py-0.5 text-xs',
          badge.tone === 'warning'
            ? 'bg-background-warning text-foreground-warning'
            : 'bg-background-tertiary text-foreground-muted'
        )}
      >
        <span aria-hidden className={cn('size-1.5 rounded-full', TONE_DOT[badge.tone])} />
        {badge.label}
      </span>
    );
  }
  const online = state === 'online';
  return (
    <span
      className={cn(
        'flex shrink-0 items-center gap-1.5 rounded-md px-1.5 py-0.5 text-xs',
        online
          ? 'bg-background-success text-foreground-success'
          : 'bg-background-error text-foreground-error'
      )}
    >
      <span
        aria-hidden
        className={cn('size-1.5 rounded-full', online ? 'bg-green-500' : 'bg-red-500')}
      />
      {online ? 'Online' : 'Offline'}
    </span>
  );
}
