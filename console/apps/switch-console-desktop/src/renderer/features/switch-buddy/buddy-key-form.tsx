import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { KeyRound } from 'lucide-react';
import { useState } from 'react';
import { ThisComputerKeyForm } from '@renderer/features/machines/this-computer-key-form';
import type { ThisComputer } from './use-this-computer';

/**
 * The key form on Meet switch-buddy's provider card: a key given to this
 * computer's agent controller (`ThisComputerKeyForm`). The key is a login
 * given to this computer as a machine, so a computer that does not run agents
 * for the workspace yet is turned on first, which starting switch-buddy here
 * would do anyway. `open`: shown straight away, for a CLI whose own sign-in
 * Console cannot run; otherwise behind a button, as a second way.
 */
export function BuddyKeyForm({
  serverId,
  provider,
  providerName,
  computer,
  turnOn,
  open: openAtFirst,
  onSignedIn,
}: {
  serverId: string;
  provider: string;
  providerName: string;
  computer: ThisComputer;
  turnOn: () => Promise<void>;
  open: boolean;
  /** Checks this computer again, once the form is done with. */
  onSignedIn: () => void;
}) {
  const [open, setOpen] = useState(openAtFirst);
  if (computer.kind === 'failed') return null;
  if (!open)
    return (
      <div>
        <Button variant="outline" size="sm" onClick={() => setOpen(true)}>
          <KeyRound className="size-3.5" />
          Use an API key instead
        </Button>
      </div>
    );
  if (computer.kind === 'ready')
    return (
      <ThisComputerKeyForm
        serverId={serverId}
        machine={computer.machine}
        provider={provider}
        onClose={() => {
          if (!openAtFirst) setOpen(false);
          onSignedIn();
        }}
      />
    );
  if (computer.kind === 'starting')
    return (
      <p className="flex items-center gap-2 text-xs text-foreground-muted" role="status">
        <Spinner className="size-3.5" />
        Getting this computer ready to take a key…
      </p>
    );
  return (
    <div className="space-y-2 rounded-lg border bg-background-1 p-3 text-sm" role="group">
      <p className="text-xs text-foreground-muted">
        Sign {providerName} in with an API key. The key is sealed to this computer, which runs your
        agents for the workspace from now on, as starting switch-buddy here would.
      </p>
      <Button size="sm" onClick={() => void turnOn()}>
        <KeyRound className="size-3.5" />
        Use an API key
      </Button>
    </div>
  );
}
