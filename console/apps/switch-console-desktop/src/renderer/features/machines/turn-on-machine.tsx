import { Button } from '@switch-console/chat-ui/primitives/button';
import { Checkbox } from '@switch-console/chat-ui/primitives/checkbox';
import { useQuery } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { rpc } from '@renderer/lib/ipc';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { type MachineSetupChoice, setupChoice } from './setup-choice';

/** The server as the person knows it: its name, and its address when that says more. */
export function serverForConsent(server: Pick<SwitchServer, 'name' | 'url'> | null): string {
  if (server === null) return 'this Switch server';
  let host: string | null = null;
  try {
    host = new URL(server.url).host;
  } catch {
    host = null;
  }
  return host && host !== server.name ? `${server.name} (${host})` : server.name;
}

/**
 * What the person agrees to by making a computer a machine of a server's
 * workspace: the server can then run agents there, as them.
 */
export function machineConsent(input: { server: string; label: string; sshHost: string | null }): {
  title: string;
  text: string;
} {
  if (input.sshHost)
    return {
      title: `Make ${input.label} a machine?`,
      text: `Console registers ${input.label} with ${input.server} and starts Switch’s agent controller there. ${input.server} can then start, change and stop agents on ${input.label}, running as your account there.`,
    };
  return {
    title: 'Run managed agents on this computer?',
    text: `Console registers this computer with ${input.server} and starts Switch’s agent controller here, in the background. ${input.server} can then start, change and stop agents on this computer, running as you.`,
  };
}

export type { MachineSetupChoice } from './setup-choice';

/**
 * The one way a computer becomes a machine of a server's workspace from
 * Console's pages: a button, then a confirmation saying which server will be
 * able to run agents there. Nothing is turned on until the person confirms.
 */
export const TurnOnMachine = observer(function TurnOnMachine({
  serverId,
  workspaceId,
  label,
  sshHost,
  buttonLabel,
  busy,
  onConfirm,
}: {
  serverId: string;
  /** The workspace it becomes a machine of: what an SSH host is offered is asked there. */
  workspaceId: string | null;
  /** The computer as the page names it: "This computer", or the host's name. */
  label: string;
  sshHost: string | null;
  buttonLabel: string;
  busy: boolean;
  onConfirm: (choice: MachineSetupChoice) => void;
}) {
  const [confirming, setConfirming] = useState(false);
  if (!confirming)
    return (
      <Button
        size="sm"
        variant="outline"
        className="w-fit"
        disabled={busy}
        onClick={() => setConfirming(true)}
      >
        {busy ? 'Turning on…' : buttonLabel}
      </Button>
    );
  return (
    <MachineConsentPrompt
      serverId={serverId}
      workspaceId={workspaceId}
      label={label}
      sshHost={sshHost}
      confirmLabel="Turn on"
      onCancel={() => setConfirming(false)}
      onConfirm={(choice) => {
        setConfirming(false);
        onConfirm(choice);
      }}
    />
  );
});

/**
 * The confirmation `TurnOnMachine` asks for, for a page that asks it from a
 * button of its own: which server will be able to run agents on the computer,
 * with Cancel and `confirmLabel`. For an SSH host whose server offers the
 * standard, self-updating controller, it also asks whether to run this
 * Console's own controller there instead: ticked to start with on a
 * development build of Console.
 */
export const MachineConsentPrompt = observer(function MachineConsentPrompt({
  serverId,
  workspaceId,
  label,
  sshHost,
  confirmLabel,
  onCancel,
  onConfirm,
}: {
  serverId: string;
  workspaceId: string | null;
  /** The computer as the page names it: "This computer", or the host's name. */
  label: string;
  sshHost: string | null;
  confirmLabel: string;
  onCancel: () => void;
  onConfirm: (choice: MachineSetupChoice) => void;
}) {
  const consent = machineConsent({
    server: serverForConsent(switchServersStore.serverById(serverId)),
    label,
    sshHost,
  });
  const offer = useQuery({
    queryKey: ['host-controller-setup-offer', workspaceId],
    queryFn: () => rpc.hostControllers.setupOffer({ workspaceId: workspaceId! }),
    enabled: sshHost !== null && workspaceId !== null,
    // Asked afresh each time: the server's flag or release may have changed.
    staleTime: 0,
    // Not asked again and again: a server that can't be asked offers no
    // release here, so the prompt shows no choice and Turn on works.
    retry: false,
  });
  // Unset until the person changes it, for this host and workspace only.
  const target = `${sshHost ?? ''}|${workspaceId ?? ''}`;
  const [chosen, setChosen] = useState<{ target: string; value: boolean } | null>(null);
  const { offered, checked, choice } = setupChoice({ sshHost, offer: offer.data, chosen, target });
  return (
    <div
      role="group"
      aria-label={consent.title}
      className="flex flex-col gap-2 rounded-md border border-border bg-background p-2 text-xs"
    >
      <p className="font-medium text-foreground">{consent.title}</p>
      <p className="text-foreground-muted">{consent.text}</p>
      {offered && (
        <label className="flex cursor-pointer items-start gap-2 text-foreground">
          <Checkbox
            checked={checked}
            onCheckedChange={(value) => setChosen({ target, value: value === true })}
            className="mt-0.5"
          />
          <span className="flex flex-col gap-0.5">
            <span>Use this Console’s controller</span>
            <span className="text-foreground-muted">
              {offer.data?.devBuild
                ? 'This is a development build of Switch Console. Untick to install the server’s release, which updates itself.'
                : `Otherwise ${label} gets the server’s release (${offer.data?.release?.version}), which updates itself.`}
            </span>
          </span>
        </label>
      )}
      <div className="flex gap-2">
        <Button size="sm" variant="outline" onClick={onCancel}>
          Cancel
        </Button>
        <Button
          size="sm"
          disabled={sshHost !== null && workspaceId !== null && offer.isPending}
          onClick={() => onConfirm(choice)}
        >
          {confirmLabel}
        </Button>
      </div>
    </div>
  );
});
