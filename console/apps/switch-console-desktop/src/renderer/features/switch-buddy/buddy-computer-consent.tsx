import { Button } from '@switch-console/chat-ui/primitives/button';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { serverForConsent } from '@renderer/features/machines/turn-on-machine';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';

/**
 * What the person agrees to so switch-buddy can run on this computer, in
 * plain words: Console lets the server start agents here, as them, while
 * Console is open (its agent controller stops when Console quits).
 */
export function buddyComputerConsent(server: string): { title: string; text: string } {
  return {
    title: 'Let Switch run agents on this computer?',
    text: `${server} will be able to start, change and stop agents on this computer while Switch Console is open, starting with switch-buddy. They run as you, with access to your files and sign-ins.`,
  };
}

/** The confirmation itself, with Cancel and `confirmLabel`. Nothing is turned on until it is confirmed. */
export const BuddyComputerConsent = observer(function BuddyComputerConsent({
  serverId,
  confirmLabel,
  onCancel,
  onConfirm,
}: {
  serverId: string;
  confirmLabel: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const consent = buddyComputerConsent(serverForConsent(switchServersStore.serverById(serverId)));
  return (
    <div
      role="group"
      aria-label={consent.title}
      className="flex flex-col gap-2 rounded-md border border-border bg-background p-2 text-xs"
    >
      <p className="font-medium text-foreground">{consent.title}</p>
      <p className="text-foreground-muted">{consent.text}</p>
      <div className="flex gap-2">
        <Button size="sm" variant="outline" onClick={onCancel}>
          Cancel
        </Button>
        <Button size="sm" onClick={onConfirm}>
          {confirmLabel}
        </Button>
      </div>
    </div>
  );
});

/** A button that asks `BuddyComputerConsent` first, and calls `onConfirm` once the person allows it. */
export function AllowThisComputer({
  serverId,
  onConfirm,
}: {
  serverId: string;
  onConfirm: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  if (!confirming)
    return (
      <Button size="sm" variant="outline" className="w-fit" onClick={() => setConfirming(true)}>
        Run switch-buddy on this computer
      </Button>
    );
  return (
    <BuddyComputerConsent
      serverId={serverId}
      confirmLabel="Allow"
      onCancel={() => setConfirming(false)}
      onConfirm={() => {
        setConfirming(false);
        onConfirm();
      }}
    />
  );
}
