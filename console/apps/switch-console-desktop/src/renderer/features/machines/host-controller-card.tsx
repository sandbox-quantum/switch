import { Card } from '@switch-console/chat-ui/components/detail-card';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { TonePill } from '@switch-console/chat-ui/primitives/tone-pill';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents-key';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import type { MachineDetail } from '@shared/core/managed-agents/managed-agents';
import { hostControllerView } from './host-controller-view';

/**
 * Console only: which agent controller an SSH host runs (the standard one,
 * updating itself from the server, or this Console's own) and why, with how
 * to change it. There is no switch: changing it means setting the host up
 * again. A controller of this Console's left beside a standard one (set up
 * again from an older Console) is listed with a way to turn it off.
 */
export function HostControllerCard({
  serverId,
  workspaceId,
  sshHost,
  machine,
}: {
  serverId: string;
  workspaceId: string | null;
  sshHost: string;
  machine: Pick<MachineDetail, 'version' | 'release'>;
}) {
  const queryClient = useQueryClient();
  const key = ['host-controller-overview', sshHost, serverId, workspaceId];
  const overview = useQuery({
    queryKey: key,
    queryFn: () => rpc.hostControllers.getOverview({ sshHost, serverId, workspaceId }),
  });
  const showConfirm = useShowModal('confirmActionModal');
  const [removing, setRemoving] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const runs = overview.data?.runs ?? null;
  const cleanup = overview.data?.cleanup ?? null;
  // A failed set-up still being cleaned up shows on its device's page even
  // when no controller runs on the host.
  if (!runs && !cleanup) return null;
  const view = runs ? hostControllerView(runs, machine) : null;
  const leftover = overview.data?.leftover ?? null;

  async function removeLeftover() {
    setRemoving(true);
    setProblem(null);
    try {
      await rpc.hostControllers.removeLeftover({ sshHost, serverId });
      // The leftover was a device of its own: the machines list drops it too.
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: key }),
        queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, serverId, 'machines'] }),
      ]);
    } catch (error) {
      const { headline, detail } = describeFailure(error, 'Could not turn it off.');
      setProblem(detail ? `${headline} ${detail}` : headline);
    } finally {
      setRemoving(false);
    }
  }

  return (
    <Card
      title={
        <span className="flex flex-wrap items-center gap-2">
          Agent controller
          {view?.badge && <TonePill tone={view.badge.tone} dot={false} label={view.badge.label} />}
        </span>
      }
    >
      <div className="flex flex-col gap-1 text-sm text-foreground">
        {view && (
          <>
            <p className="font-medium">{view.title}</p>
            {view.lines.map((line) => (
              <p key={line} className="[overflow-wrap:anywhere]">
                {line}
              </p>
            ))}
            <p className="text-xs text-foreground-muted">
              To change this, remove the host under Settings → Remote hosts, then add it and set it
              up again.
            </p>
          </>
        )}
        {cleanup && (
          <div
            className={`${view ? 'mt-2 ' : ''}flex flex-col gap-1 rounded-md border border-border p-2 text-xs`}
          >
            <p className="font-medium">A failed setup is still being cleaned up</p>
            <p className="[overflow-wrap:anywhere]">{cleanup.reason}</p>
            <p className="text-foreground-muted">
              Console keeps trying by itself, and again when this host is set up or removed, and
              when Console starts.
            </p>
          </div>
        )}
        {leftover && (
          <div className="mt-2 flex flex-col gap-1.5 rounded-md border border-border p-2 text-xs">
            <p>
              This Console’s own controller is still set up on this host too ({leftover.name}), from
              before. It runs as a device of its own beside the standard one.
            </p>
            <Button
              size="sm"
              variant="outline"
              className="w-fit"
              disabled={removing}
              onClick={() =>
                showConfirm({
                  title: `Turn off ${leftover.name}?`,
                  description:
                    'Console removes this controller from Switch and from the host, with its folder. The standard controller is not touched. It is refused while agents run on it.',
                  confirmLabel: 'Turn it off',
                  onSuccess: () => void removeLeftover(),
                })
              }
            >
              {removing ? 'Turning off…' : 'Turn it off'}
            </Button>
            {problem && <p className="text-destructive">{problem}</p>}
          </div>
        )}
      </div>
    </Card>
  );
}
