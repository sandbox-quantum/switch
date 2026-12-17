import { Info } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import { MACHINE_REST_BADGE, type MachineRest } from '../model/cloud-machine-state';
import { cn } from '../model/cn';
import type { PlacementTone } from '../model/provider-placement';
import { Button } from '../primitives/button';
import {
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import { Spinner } from '../primitives/spinner';

/** A provider the agent could run with on one device, as that device last reported it. */
export type PlacementProvider = {
  id: string;
  name: string;
  icon?: ReactNode;
  /** The device can run the agent with it (`providerReadiness`). */
  usable: boolean;
  tone: PlacementTone;
  line: string;
};

/** A device the agent could run on, and the providers it could run with there. */
export type PlacementMachine = {
  id: string;
  name: string;
  kind: string;
  kindLabel?: string;
  icon?: ReactNode;
  state: string;
  /** Why a Switch Cloud machine that is not connected rests (`deviceRest`); null otherwise. */
  rest: MachineRest | null;
  thisComputer: boolean;
  /** The device the agent runs on now. */
  current: boolean;
  /** It can take the agent with one of its providers (`moveTargetOn`). */
  selectable: boolean;
  selectabilityTone: PlacementTone;
  selectabilityLine: string;
  namesake: string | null;
  providers: PlacementProvider[];
};

/** What the wizard saves: the device and provider picked, each null where it stays as it is. */
export type PlacementChange = { machineId: string | null; providerId: string | null };

export type AgentPlacementModalProps = {
  agentName: string;
  currentProviderId: string;
  workingDirectory: string | null;
  /** Every device, the current one included; null while they load. */
  machines: PlacementMachine[] | null;
  machinesError: string | null;
  saving: boolean;
  saveError: string | null;
  onSave: (change: PlacementChange) => Promise<void>;
  onClose: () => void;
  /** Opens Settings → AI providers, where more providers are set up. */
  onSetUpProviders: () => void;
  confirmButtonRef?: React.RefObject<HTMLButtonElement | null>;
};

export const LINE_TEXT = {
  ok: 'text-foreground-muted',
  warning: 'text-foreground-warning',
  problem: 'text-foreground-error',
  idle: 'text-foreground-muted',
} as const;

const TONE_PILL_COLORS = {
  ok: 'bg-green-500/10 text-green-700 dark:text-green-400',
  problem: 'bg-red-500/10 text-red-700 dark:text-red-400',
  idle: 'bg-gray-500/10 text-gray-700 dark:text-gray-400',
  warning: 'bg-yellow-500/10 text-yellow-700 dark:text-yellow-400',
} as const;

export function TonePill({
  tone,
  label,
  dot = true,
}: {
  tone: keyof typeof TONE_PILL_COLORS;
  label: string;
  dot?: boolean;
}) {
  return (
    <span
      className={cn(
        'flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-xs font-medium',
        TONE_PILL_COLORS[tone]
      )}
    >
      {dot && <span className="size-1.5 rounded-full bg-current" />}
      {label}
    </span>
  );
}

function RadioRow({
  picked,
  disabled,
  onPick,
  icon,
  children,
}: {
  picked: boolean;
  disabled: boolean;
  onPick: () => void;
  icon: ReactNode;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      role="radio"
      aria-checked={picked}
      disabled={disabled}
      onClick={onPick}
      className={cn(
        'flex w-full items-center gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors',
        picked ? 'border-foreground' : 'border-border',
        disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer hover:bg-[var(--sel-soft)]'
      )}
    >
      <span
        aria-hidden
        className={cn(
          'flex size-4 shrink-0 items-center justify-center rounded-full border',
          picked ? 'border-foreground' : 'border-border'
        )}
      >
        {picked && <span className="size-2 rounded-full bg-foreground" />}
      </span>
      {icon && <span className="flex size-6 shrink-0 items-center justify-center">{icon}</span>}
      <span className="min-w-0 flex-1">{children}</span>
    </button>
  );
}

function machineName(machine: PlacementMachine): string {
  return machine.thisComputer ? 'This computer' : machine.name;
}

function MachineRow({
  machine,
  picked,
  onPick,
}: {
  machine: PlacementMachine;
  picked: boolean;
  onPick: () => void;
}) {
  const online = machine.state === 'online';
  const kindLabel =
    machine.kindLabel ??
    (machine.kind === 'ec2' ? 'Cloud' : machine.kind === 'unknown' ? null : 'Desktop');
  return (
    <RadioRow
      picked={picked}
      disabled={!machine.selectable}
      onPick={onPick}
      icon={
        machine.icon ?? (
          <span className="text-xs text-foreground-muted">
            {machine.kind === 'ec2' ? '☁️' : '💻'}
          </span>
        )
      }
    >
      <span className="flex min-w-0 flex-wrap items-center gap-2">
        <span className="truncate text-sm text-foreground">{machineName(machine)}</span>
        {machine.current && <TonePill tone="idle" dot={false} label="Current" />}
        {!machine.thisComputer && kindLabel && (
          <TonePill tone="idle" dot={false} label={kindLabel} />
        )}
        {!online && machine.rest ? (
          <TonePill
            tone={MACHINE_REST_BADGE[machine.rest].tone}
            label={MACHINE_REST_BADGE[machine.rest].label}
          />
        ) : (
          <TonePill tone={online ? 'ok' : 'problem'} label={online ? 'Online' : 'Offline'} />
        )}
        {machine.namesake && (
          <span className="shrink-0 text-xs text-foreground-muted">{machine.namesake}</span>
        )}
      </span>
      {machine.selectabilityLine && (
        <span className={cn('mt-0.5 block text-xs', LINE_TEXT[machine.selectabilityTone])}>
          {machine.selectabilityLine}
        </span>
      )}
    </RadioRow>
  );
}

function ProviderRow({
  option,
  current,
  picked,
  onPick,
}: {
  option: PlacementProvider;
  current: boolean;
  picked: boolean;
  onPick: () => void;
}) {
  return (
    <RadioRow picked={picked} disabled={!option.usable} onPick={onPick} icon={option.icon}>
      <span className="flex min-w-0 items-center gap-2">
        <span className="truncate text-sm text-foreground">{option.name}</span>
        {current && <TonePill tone="idle" dot={false} label="Current" />}
      </span>
      {option.line && (
        <span className={cn('mt-0.5 block text-xs', LINE_TEXT[option.tone])}>{option.line}</span>
      )}
    </RadioRow>
  );
}

/** The providers to list on a device: usable first, the current one leading them, then by name. */
function sortedProviders(machine: PlacementMachine, currentProviderId: string) {
  return [...machine.providers].sort(
    (a, b) =>
      Number(b.usable) - Number(a.usable) ||
      Number(b.id === currentProviderId) - Number(a.id === currentProviderId) ||
      a.name.localeCompare(b.name)
  );
}

/** The provider picked on a device until the person picks another: its own where it runs there. */
function defaultProvider(machine: PlacementMachine, currentProviderId: string): string | null {
  return sortedProviders(machine, currentProviderId).find((p) => p.usable)?.id ?? null;
}

function sortedMachines(machines: PlacementMachine[]): PlacementMachine[] {
  return [...machines].sort(
    (a, b) =>
      Number(b.current) - Number(a.current) ||
      Number(b.selectable) - Number(a.selectable) ||
      Number(b.thisComputer) - Number(a.thisComputer) ||
      a.name.localeCompare(b.name)
  );
}

/**
 * Changes where a managed agent runs and the AI provider it runs with, in two
 * steps: the device first, then a provider that device can run, so a move to
 * a device without the agent's provider switches the provider with it in one
 * save. Each device and provider says whether it can take the agent, by the
 * rules Switch places an agent by; the ones that cannot are listed but not
 * picked.
 */
export function AgentPlacementModal({
  agentName,
  currentProviderId,
  workingDirectory,
  machines,
  machinesError,
  saving,
  saveError,
  onSave,
  onClose,
  onSetUpProviders,
  confirmButtonRef,
}: AgentPlacementModalProps) {
  const current = machines?.find((m) => m.current) ?? null;
  const [step, setStep] = useState<'device' | 'provider'>('device');
  const [pickedMachine, setPickedMachine] = useState<string | null>(null);
  const [pickedProvider, setPickedProvider] = useState<string | null>(null);

  const machine =
    machines?.find((m) => m.id === (pickedMachine ?? current?.id) && m.selectable) ?? null;
  const onProviderStep = step === 'provider' && machine !== null;
  const provider =
    machine?.providers.find((p) => p.id === pickedProvider && p.usable)?.id ??
    (machine ? defaultProvider(machine, currentProviderId) : null);
  const moves = machine !== null && !machine.current;
  const switches = provider !== null && provider !== currentProviderId;
  const providerName = machine?.providers.find((p) => p.id === provider)?.name ?? provider;

  const confirmLabel = saving
    ? 'Saving…'
    : moves && switches
      ? `Move and switch to ${providerName}`
      : moves
        ? 'Move'
        : switches
          ? `Switch to ${providerName}`
          : 'Save';

  const handleSave = async () => {
    if (!machine || !provider || (!moves && !switches)) return;
    try {
      await onSave({
        machineId: moves ? machine.id : null,
        providerId: switches ? provider : null,
      });
    } catch {
      // Shown through `saveError` by the app.
    }
  };

  const list =
    machinesError !== null ? (
      <p role="alert" className="text-sm text-destructive">
        {machinesError}
      </p>
    ) : machines === null ? (
      <Spinner />
    ) : null;

  return (
    <>
      <DialogHeader>
        <DialogTitle>Change {agentName}&apos;s device or AI provider</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-3 pt-0">
        {!onProviderStep ? (
          <>
            <DialogDescription>
              Step 1 of 2: pick the device {agentName} runs on. Next you pick the AI provider it
              runs with there.
            </DialogDescription>
            <p id="placement-device-label" className="text-[12px] text-foreground-muted">
              Device
            </p>
            {list ?? (
              <div
                role="radiogroup"
                aria-labelledby="placement-device-label"
                className="max-h-[360px] space-y-2 overflow-y-auto"
              >
                {sortedMachines(machines!).map((each) => (
                  <MachineRow
                    key={each.id}
                    machine={each}
                    picked={machine?.id === each.id}
                    onPick={() => {
                      setPickedMachine(each.id);
                      setPickedProvider(null);
                    }}
                  />
                ))}
              </div>
            )}
          </>
        ) : (
          <>
            <DialogDescription>
              Step 2 of 2: pick the AI provider {agentName} runs with on {machineName(machine)}.
              Only the ones installed and signed in there can be picked.
            </DialogDescription>
            <p id="placement-provider-label" className="text-[12px] text-foreground-muted">
              AI provider
            </p>
            <div
              role="radiogroup"
              aria-labelledby="placement-provider-label"
              className="max-h-[360px] space-y-2 overflow-y-auto"
            >
              {sortedProviders(machine, currentProviderId).map((option) => (
                <ProviderRow
                  key={option.id}
                  option={option}
                  current={option.id === currentProviderId}
                  picked={provider === option.id}
                  onPick={() => setPickedProvider(option.id)}
                />
              ))}
            </div>
            <p className="text-xs text-foreground-muted">
              Need another AI provider? Set it up in{' '}
              <button
                type="button"
                className="cursor-pointer text-foreground underline-offset-2 hover:underline"
                onClick={onSetUpProviders}
              >
                Settings → AI providers
              </button>
              .
            </p>
            {moves && (
              <p className="flex gap-2 rounded-md bg-background-tertiary px-3 py-2 text-xs text-foreground-muted">
                <Info className="mt-px size-3.5 shrink-0" />
                <span>
                  {agentName} stops on {current ? machineName(current) : 'its device'} and starts on{' '}
                  {machineName(machine)}; its chats, rooms and settings stay the same. Files in its
                  working folder{workingDirectory ? ` (${workingDirectory})` : ''} don&apos;t move:
                  anything it needs from there must be on the new device.
                </span>
              </p>
            )}
            {saveError && (
              <p role="alert" className="text-xs text-destructive">
                {saveError}
              </p>
            )}
          </>
        )}
      </DialogContentArea>
      <DialogFooter>
        {onProviderStep ? (
          <>
            <Button variant="outline" onClick={() => setStep('device')} disabled={saving}>
              Back
            </Button>
            <Button
              ref={confirmButtonRef}
              onClick={() => void handleSave()}
              disabled={!provider || (!moves && !switches) || saving}
            >
              {confirmLabel}
            </Button>
          </>
        ) : (
          <>
            <Button variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button
              ref={confirmButtonRef}
              onClick={() => setStep('provider')}
              disabled={machine === null}
            >
              Next
            </Button>
          </>
        )}
      </DialogFooter>
    </>
  );
}
