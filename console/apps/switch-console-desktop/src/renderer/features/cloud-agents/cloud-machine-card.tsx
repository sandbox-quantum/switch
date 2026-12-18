import { CloudUpdateSection } from '@switch-console/chat-ui/components/cloud-update';
import type { DeviceCloudUpdate } from '@switch-console/chat-ui/contracts/devices';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Progress } from '@switch-console/chat-ui/primitives/progress';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { cn } from '@renderer/utils/utils';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import {
  boxWait,
  firstSeenStarts,
  gettingReadyNotice,
  type MachineAction,
  machinePresentation,
} from './cloud-machine-state';
import { CLOUD_MACHINES_KEY } from './use-cloud-agents';
import { useEverySecond } from './use-every-second';

function gigabytes(bytes: number): string {
  return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
}

/** The owner's cloud machine: its state, disk, stop, start and retry, and its version and updating it. */
export function CloudMachineCard({
  machine,
  serverId,
  update,
}: {
  machine: CloudMachine;
  serverId: string;
  /** Its version and updating it; null where its server says nothing of its version. */
  update: DeviceCloudUpdate | null;
}) {
  const now = Date.now();
  const shown = machinePresentation(machine, now);
  // While it restarts onto a new version it is neither stopped nor started by hand, as on the web.
  const updateState = update?.version.update?.state;
  const restarting = updateState === 'restarting' || updateState === 'starting';
  const updatingTitle = restarting
    ? 'Your cloud device is updating. This takes a few minutes.'
    : undefined;
  // From the box's own start time, so leaving the card and coming back keeps the wait.
  const notice = gettingReadyNotice(machine, now, firstSeenStarts);
  const wait = notice && boxWait(notice);
  useEverySecond(Boolean(wait));
  const [pending, setPending] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  useEffect(() => setActionError(null), [machine.revision, machine.state]);
  const [confirmStop, setConfirmStop] = useState(false);
  // The revision a Try again started the box over at, while it is still on it.
  const [startedOver, setStartedOver] = useState<number | null>(null);
  const queryClient = useQueryClient();
  const run = async (action: MachineAction) => {
    setPending(true);
    setActionError(null);
    try {
      const updated = await rpc.switchServers.cloudMachineLifecycle(
        serverId,
        machine.machine_id,
        action,
        machine.revision
      );
      if (action === 'retry') setStartedOver(updated.revision);
      await queryClient.invalidateQueries({ queryKey: [CLOUD_MACHINES_KEY] });
      setConfirmStop(false);
    } catch (error) {
      setActionError(failureText(error, 'Machine operation failed.'));
      void queryClient.invalidateQueries({ queryKey: [CLOUD_MACHINES_KEY] });
    } finally {
      setPending(false);
    }
  };
  const agentCount = machine.agents.length;
  return (
    <div className="mb-[14px] rounded-[11px] bg-[var(--surface-2)] p-[14px]">
      <div className="text-sm font-medium">Cloud machine</div>
      <div className="text-xs text-foreground-muted">
        {restarting ? 'Updating' : wait ? wait.line : shown.label}
        {machine.instance_type && ` · ${machine.instance_type}`} · {agentCount}{' '}
        {agentCount === 1 ? 'agent' : 'agents'}
      </div>
      {notice && (
        <div
          role="status"
          className={cn('mt-2 text-xs', wait?.attention && 'text-foreground-warning')}
        >
          {!wait ? (
            <p>
              Waiting for room in Switch Cloud. Your box starts as soon as there is room. You can
              carry on where you left off.
            </p>
          ) : notice.kind === 'slow' ? (
            <>
              <p>{wait.helper}</p>
              {notice.retry && (
                <Button
                  variant="outline"
                  size="sm"
                  className="mt-1"
                  disabled={pending}
                  onClick={() => void run('retry')}
                >
                  Try again
                </Button>
              )}
            </>
          ) : (
            <p>
              {startedOver === machine.revision && 'Started your cloud box again. '}
              {wait.helper}
            </p>
          )}
        </div>
      )}
      {shown.retainUntil && (
        <p className="mt-2 text-xs">
          Its disk is deleted on {new Date(shown.retainUntil).toLocaleDateString()}. Add a cloud
          agent before then to keep it.
        </p>
      )}
      {shown.disk && (
        <div className="mt-2 max-w-[360px]">
          <Progress value={shown.disk.usedPercent} aria-label="Disk used" />
          <p className="mt-1 text-xs text-foreground-muted">
            {gigabytes(shown.disk.availableBytes)} free of {gigabytes(shown.disk.totalBytes)}
          </p>
          {shown.disk.low && (
            <p className="mt-1 text-xs text-foreground-warning">
              Low disk space. The disk cannot grow: remove files or agents you do not need.
            </p>
          )}
        </div>
      )}
      {shown.problem && (
        <p role="alert" className="mt-2 text-xs text-destructive">
          {shown.problem}
        </p>
      )}
      {actionError && (
        <p role="alert" className="mt-2 text-xs text-destructive">
          {actionError}
        </p>
      )}
      {shown.actions.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-1">
          {shown.actions.includes('start') && (
            <Button
              variant="outline"
              size="sm"
              disabled={pending || restarting}
              title={updatingTitle}
              onClick={() => void run('start')}
            >
              Start machine
            </Button>
          )}
          {shown.actions.includes('stop') && !confirmStop && (
            <Button
              variant="ghost"
              size="sm"
              disabled={pending || restarting}
              title={updatingTitle}
              onClick={() => setConfirmStop(true)}
            >
              Stop machine
            </Button>
          )}
          {shown.actions.includes('retry') && (
            <Button
              variant="outline"
              size="sm"
              disabled={pending || restarting}
              title={updatingTitle}
              onClick={() => void run('retry')}
            >
              Retry
            </Button>
          )}
        </div>
      )}
      {confirmStop && shown.actions.includes('stop') && (
        <div className="mt-2 text-xs">
          <p>
            Stop the machine? Every agent on it stops, and mentions will not wake it. Start it again
            here.
          </p>
          <Button size="sm" disabled={pending} onClick={() => void run('stop')}>
            Stop machine
          </Button>
          <Button variant="ghost" size="sm" onClick={() => setConfirmStop(false)}>
            Cancel
          </Button>
        </div>
      )}
      {update && (
        <div className="mt-3">
          <CloudUpdateSection {...update} layout="card" />
        </div>
      )}
    </div>
  );
}
