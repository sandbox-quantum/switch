import { Button } from '@switch-console/chat-ui/primitives/button';
import { CopyButton } from '@switch-console/chat-ui/primitives/copy-button';
import {
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Field, FieldGroup, FieldLabel } from '@switch-console/chat-ui/primitives/field';
import { Input } from '@switch-console/chat-ui/primitives/input';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import { observer } from 'mobx-react-lite';
import { useEffect, useReducer, useState } from 'react';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import {
  enrollCommand,
  enrollmentRefusal,
  installCommand,
  MAX_MACHINE_DESCRIPTION,
  MAX_MACHINE_NAME,
} from '@shared/core/managed-agents/machine-enrollment';
import { addDeviceRefusal } from './machine-state';

type Props = BaseModalProps<void> & { serverId: string };

/**
 * Adds a machine in two steps: name it, then run the one command that
 * installs its agents controller and enrolls it with a one-time code, issued
 * when the dialog opens. The code is shown once: closing discards it, and
 * opening again issues a new one. The name and description go into the
 * commands, so the machine enrolls with them.
 *
 * Where no other device could reach the server, it says why in place of both
 * steps: a server Console runs on this computer without asking it for a
 * code, any other once the server or the address it would use says so.
 */
export const AddMachineModal = observer(function AddMachineModal({ serverId, onClose }: Props) {
  const [step, setStep] = useState<'name' | 'install'>('name');
  const [otherWays, setOtherWays] = useState(false);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const server = switchServersStore.serverById(serverId);
  const onThisComputer = server ? addDeviceRefusal(server) : null;
  // A fresh code each time the dialog opens or "New code" is pressed, never one from the cache.
  const [opening, setOpening] = useState(() => crypto.randomUUID());
  const enrollment = useQuery({
    queryKey: ['machine-enrollment', serverId, opening],
    queryFn: () => rpc.managedAgents.machineEnrollment(serverId),
    enabled: onThisComputer === null,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });
  const nameTooLong = name.trim().length > MAX_MACHINE_NAME;
  const descriptionTooLong = description.trim().length > MAX_MACHINE_DESCRIPTION;
  const issued = enrollment.data;
  const machine = { name, description };
  // Nothing else re-renders the dialog when the code runs out.
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  useEffect(() => {
    if (!issued) return;
    const timer = setTimeout(
      rerender,
      Math.max(0, new Date(issued.expiresAt).getTime() - Date.now()) + 500
    );
    return () => clearTimeout(timer);
  }, [issued]);
  const expired = issued !== undefined && new Date(issued.expiresAt).getTime() <= Date.now();
  const refused = onThisComputer ?? (issued ? enrollmentRefusal(issued) : null);
  const naming = step === 'name' && refused === null;

  return (
    <>
      <DialogHeader>
        <DialogTitle>Add a device</DialogTitle>
        {refused === null && (
          <DialogDescription>
            {naming ? 'Step 1 of 2 · Name it' : 'Step 2 of 2 · Install it'}
          </DialogDescription>
        )}
      </DialogHeader>
      <DialogContentArea className="space-y-4 pt-0">
        {refused !== null ? (
          <p
            role="status"
            className="rounded-md border border-border-warning bg-background-warning px-3 py-2 text-sm text-foreground-warning"
          >
            {refused}
          </p>
        ) : naming ? (
          <>
            <p className="text-sm text-foreground-muted">
              Add a computer, server or VM to run your agents on. Your devices connect to Switch via
              the agent controller CLI.
            </p>
            <FieldGroup>
              <Field>
                <FieldLabel>Name (optional)</FieldLabel>
                <Input
                  autoFocus
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Defaults to the device's host name"
                />
                {nameTooLong && (
                  <p className="mt-1 text-xs text-destructive">
                    At most {MAX_MACHINE_NAME} characters.
                  </p>
                )}
              </Field>
              <Field>
                <FieldLabel>Description (optional)</FieldLabel>
                <Input
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="What it is for, such as the build box in the office"
                />
                {descriptionTooLong && (
                  <p className="mt-1 text-xs text-destructive">
                    At most {MAX_MACHINE_DESCRIPTION} characters.
                  </p>
                )}
              </Field>
            </FieldGroup>
          </>
        ) : enrollment.error ? (
          <p role="alert" className="text-sm text-destructive">
            {failureText(enrollment.error, 'Could not issue an enrollment code.')}
          </p>
        ) : !issued ? (
          <Spinner />
        ) : (
          <>
            <p className="text-sm text-foreground-muted">
              Paste this in a terminal on the device you&apos;re adding.
            </p>

            {issued.fallback && (
              <p
                role="status"
                className="rounded-md border border-border-warning bg-background-warning px-3 py-2 text-xs text-foreground-warning"
              >
                This server has no public address set, so the command uses the address this Console
                reaches it at, {issued.serverUrl}. If the device reaches Switch at another address,
                change <code>--server</code> to that.
              </p>
            )}

            <CommandBlock
              title="Install CLI, enroll and start"
              command={installCommand(issued.serverUrl, issued.code, machine)}
              note="Installs the controller and runs it as a background service. Needs Linux or macOS and Node 22.13+."
            />

            <div>
              <Button
                size="sm"
                variant="ghost"
                aria-expanded={otherWays}
                onClick={() => setOtherWays((shown) => !shown)}
              >
                {otherWays ? 'Hide other ways to enroll' : 'Other ways to enroll'}
              </Button>
              {otherWays && (
                <div className="mt-2 space-y-2">
                  <CommandBlock
                    title="CLI already installed"
                    command={enrollCommand(issued.serverUrl, issued.code, machine)}
                    note="Then start it:"
                  />
                  <CommandBlock command="switch-agent-controller install-service" />
                  <CommandBlock
                    title="Code only"
                    command={issued.code}
                    note="For a controller that asks for the code."
                  />
                </div>
              )}
            </div>

            <p className="flex items-center gap-2 text-xs">
              {expired ? (
                <span role="alert" className="text-destructive">
                  The code has expired: get a new one before running the command.
                </span>
              ) : (
                <span className="text-foreground-muted">
                  The code works once, until {new Date(issued.expiresAt).toLocaleTimeString()}.
                  Device not showing up? Run <code>switch-agent-controller doctor</code> on it.
                </span>
              )}
              <Button size="sm" variant="ghost" onClick={() => setOpening(crypto.randomUUID())}>
                New code
              </Button>
            </p>
          </>
        )}
      </DialogContentArea>
      <DialogFooter>
        {refused !== null ? (
          <Button onClick={onClose}>Done</Button>
        ) : naming ? (
          <>
            <Button variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button disabled={nameTooLong || descriptionTooLong} onClick={() => setStep('install')}>
              Continue
            </Button>
          </>
        ) : (
          <>
            <Button variant="outline" onClick={() => setStep('name')}>
              Back
            </Button>
            <Button onClick={onClose}>Done</Button>
          </>
        )}
      </DialogFooter>
    </>
  );
});

function CommandBlock({
  title,
  command,
  note,
}: {
  title?: string;
  command: string;
  note?: string;
}) {
  return (
    <div>
      {title && <h4 className="mb-1 text-sm font-medium text-foreground">{title}</h4>}
      <div className="flex items-start gap-1 rounded-md bg-background-1 px-3 py-2">
        <code className="min-w-0 flex-1 font-mono text-xs break-all text-foreground select-all">
          {command}
        </code>
        <CopyButton value={command} />
      </div>
      {note && <p className="mt-1 text-xs text-foreground-muted">{note}</p>}
    </div>
  );
}
