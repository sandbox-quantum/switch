import { Info } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import { cn } from '../model/cn';
import { type PlacementTone, providerChangeNote } from '../model/provider-placement';
import { Button } from '../primitives/button';
import {
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import { Spinner } from '../primitives/spinner';
import { LINE_TEXT, TonePill } from './move-agent-modal';

/** A provider the agent could run instead, as its machine last reported it. */
export type ChangeProviderOption = {
  id: string;
  name: string;
  icon?: ReactNode;
  /** The machine can run the agent with it (`providerReadiness`). */
  usable: boolean;
  tone: PlacementTone;
  line: string;
};

export type ChangeProviderModalProps = {
  agentName: string;
  currentProviderId: string;
  currentProviderName: string;
  /** The machine the agent runs on; null when it is on none. */
  machineName: string | null;
  /** Null while they load. */
  options: ChangeProviderOption[] | null;
  optionsError: string | null;
  saving: boolean;
  saveError: string | null;
  onChange: (providerId: string) => Promise<void>;
  onClose: () => void;
  confirmButtonRef?: React.RefObject<HTMLButtonElement | null>;
};

function ProviderRow({
  option,
  current,
  picked,
  onPick,
}: {
  option: ChangeProviderOption;
  current: boolean;
  picked: boolean;
  onPick: () => void;
}) {
  const selectable = option.usable && !current;
  return (
    <button
      type="button"
      role="radio"
      aria-checked={picked}
      disabled={!selectable}
      onClick={onPick}
      className={cn(
        'flex w-full items-center gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors',
        picked ? 'border-foreground' : 'border-border',
        selectable ? 'cursor-pointer hover:bg-[var(--sel-soft)]' : 'cursor-not-allowed opacity-60'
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
      {option.icon && (
        <span className="flex size-6 shrink-0 items-center justify-center">{option.icon}</span>
      )}
      <span className="min-w-0 flex-1">
        <span className="flex min-w-0 items-center gap-2">
          <span className="truncate text-sm text-foreground">{option.name}</span>
          {current && <TonePill tone="idle" dot={false} label="Current" />}
        </span>
        <span className={cn('mt-0.5 block text-xs', LINE_TEXT[option.tone])}>{option.line}</span>
      </span>
    </button>
  );
}

/**
 * Changes the provider a managed agent runs on its machine. Each provider
 * says whether the machine can run it, by the rules Switch places an agent
 * by; the ones it cannot are listed but not picked. Moving the agent to
 * another machine is the move dialog's.
 */
export function ChangeProviderModal({
  agentName,
  currentProviderId,
  currentProviderName,
  machineName,
  options,
  optionsError,
  saving,
  saveError,
  onChange,
  onClose,
  confirmButtonRef,
}: ChangeProviderModalProps) {
  const [picked, setPicked] = useState<string | null>(null);
  const chosen =
    options?.find((o) => o.id === picked && o.usable && o.id !== currentProviderId) ?? null;
  // Usable first, the current one leading them, then by name.
  const sorted = options
    ? [...options].sort(
        (a, b) =>
          Number(b.id === currentProviderId) - Number(a.id === currentProviderId) ||
          Number(b.usable) - Number(a.usable) ||
          a.name.localeCompare(b.name)
      )
    : null;

  const handleChange = async () => {
    if (!chosen) return;
    try {
      await onChange(chosen.id);
    } catch {
      // Shown through `saveError` by the app.
    }
  };

  return (
    <>
      <DialogHeader>
        <DialogTitle>Change {agentName}&apos;s AI provider</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-3 pt-0">
        <DialogDescription>
          {agentName} runs with {currentProviderName}
          {machineName ? ` on ${machineName}` : ''}. Pick the provider to run it with instead; only
          the ones installed and signed in there can be picked.
        </DialogDescription>
        <p id="change-provider-label" className="text-[12px] text-foreground-muted">
          Run with
        </p>
        {optionsError ? (
          <p role="alert" className="text-sm text-destructive">
            {optionsError}
          </p>
        ) : sorted === null ? (
          <Spinner />
        ) : (
          <div
            role="radiogroup"
            aria-labelledby="change-provider-label"
            className="max-h-[360px] space-y-2 overflow-y-auto"
          >
            {sorted.map((option) => (
              <ProviderRow
                key={option.id}
                option={option}
                current={option.id === currentProviderId}
                picked={chosen?.id === option.id}
                onPick={() => setPicked(option.id)}
              />
            ))}
          </div>
        )}
        <p className="flex gap-2 rounded-md bg-background-tertiary px-3 py-2 text-xs text-foreground-muted">
          <Info className="mt-px size-3.5 shrink-0" />
          <span>{providerChangeNote(agentName)}</span>
        </p>
        {saveError && (
          <p role="alert" className="text-xs text-destructive">
            {saveError}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          Cancel
        </Button>
        <Button
          ref={confirmButtonRef}
          onClick={() => void handleChange()}
          disabled={!chosen || saving}
        >
          {saving ? 'Changing…' : chosen ? `Switch to ${chosen.name}` : 'Switch provider'}
        </Button>
      </DialogFooter>
    </>
  );
}
