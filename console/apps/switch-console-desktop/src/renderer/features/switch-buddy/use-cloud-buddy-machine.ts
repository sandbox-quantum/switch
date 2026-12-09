import { useQuery } from '@tanstack/react-query';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  type CloudBoxesFull,
  cloudBoxesFull,
} from '@renderer/features/locations/components/add-agent-modal/cloud-boxes-full';
import {
  cloudFailureLine,
  cloudWaitLine,
  ensurePollDelay,
} from '@renderer/features/locations/components/add-agent-modal/cloud-wait';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents-key';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import { RpcError } from '@shared/lib/ipc/rpc-error';

/** How often the box's controller is looked for among the person's machines while it starts. */
const MACHINES_POLL_MS = 3000;

/**
 * The person's Switch Cloud box, as Meet switch-buddy waits for it.
 *
 * - `starting`: claimed and on its way (or being woken), `line` says how far
 *   in the words the new agent form uses.
 * - `ready`: its controller is online, so the buddy can be made on `machine`.
 * - `full`: the person has a box in as many workspaces as they may; a limit,
 *   not a failure, said in the form's words.
 * - `failed`: it could not be had or started; `error` says why and
 *   `retryable` whether Try again can change that.
 */
export type CloudBuddyMachine =
  | { kind: 'starting'; line: string }
  | { kind: 'ready'; machine: OwnedMachine }
  | { kind: 'full'; notice: CloudBoxesFull }
  | { kind: 'failed'; error: string; retryable: boolean };

/**
 * What the page says when the server, asked again as the claim was refused,
 * says the account is in no workspace: a box is started in one.
 */
export const NO_WORKSPACE_LINE =
  'Your account is not in a workspace on this server, and a cloud box is started in one. Join or create a workspace, then try again.';

/** Whether the box is asleep or its owner stopped it, and so is started again for the buddy. */
export function needsWaking(machine: CloudMachine): boolean {
  return !machine.stopped_by_admin && (machine.desired_state === 'stopped' || machine.sleeping);
}

/**
 * Where the box stands, from the claim (`claimed`, or `claimError` when it
 * failed), the person's machines on the server, and why waking it failed.
 */
export function cloudBuddyMachine(input: {
  claimed: CloudMachine | undefined;
  claimError: unknown;
  wakeError: unknown;
  machines: OwnedMachine[] | null | undefined;
  now: number;
}): CloudBuddyMachine {
  const { claimed, claimError, wakeError, machines, now } = input;
  const full = cloudBoxesFull(claimError);
  if (full) return { kind: 'full', notice: full };
  if (wakeError)
    return {
      kind: 'failed',
      error: failureText(wakeError, 'Your cloud box could not be started.'),
      retryable: true,
    };
  if (claimed === undefined) {
    if (claimError instanceof RpcError && claimError.code === 'CloudMachineNeedsWorkspaceError')
      return { kind: 'failed', error: NO_WORKSPACE_LINE, retryable: true };
    if (claimError) return { kind: 'failed', error: cloudFailureLine(claimError), retryable: true };
    return { kind: 'starting', line: 'Asking for your cloud box…' };
  }
  if (claimed.stopped_by_admin)
    return {
      kind: 'failed',
      error: 'A Switch administrator stopped your cloud box. Contact them to have it released.',
      retryable: false,
    };
  if (claimed.state === 'error')
    return {
      kind: 'failed',
      error: claimed.error ?? 'Your cloud box did not start.',
      retryable: true,
    };
  const controller = machines?.find((machine) => machine.id === claimed.controller_id) ?? null;
  if (controller?.state === 'online') return { kind: 'ready', machine: controller };
  if (needsWaking(claimed)) return { kind: 'starting', line: 'Starting your cloud box again…' };
  return { kind: 'starting', line: cloudWaitLine(claimed, now) };
}

/**
 * Claims the person's cloud box for the buddy and follows it until its
 * controller is online, as the dashboard's Get started does: one asleep or
 * stopped by its owner is started again, and a claim that fails is asked
 * again, less often each time, until the server refuses it for good
 * (`ensurePollDelay`). A claim refused for an account in no workspace is
 * refused only once main has asked the server again, so it stops there, and
 * Try again asks once more. Nothing is claimed until `enabled`: the page holds it
 * back while the person may already have a buddy, or chose this computer.
 */
export function useCloudBuddyMachine({
  serverId,
  workspaceId,
  enabled,
}: {
  serverId: string;
  workspaceId: string;
  enabled: boolean;
}): { state: CloudBuddyMachine; retry: () => void; refresh: () => void } {
  const failures = useRef(0);
  const claim = useQuery({
    queryKey: ['buddy-cloud-machine', serverId, workspaceId],
    queryFn: async () => {
      try {
        const claimed = await rpc.switchServers.ensureCloudMachine(serverId);
        failures.current = 0;
        return claimed;
      } catch (error) {
        failures.current += 1;
        throw error;
      }
    },
    enabled,
    retry: false,
    refetchInterval: (query) =>
      ensurePollDelay({
        hasData: query.state.data !== undefined,
        error: query.state.error,
        failuresInARow: failures.current,
      }),
  });
  const machines = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, serverId, 'machines', workspaceId],
    queryFn: () => rpc.managedAgents.machines(serverId),
    enabled,
    refetchInterval: MACHINES_POLL_MS,
  });

  const [wakeError, setWakeError] = useState<unknown>(null);
  // The box last woken, so a wake is sent once rather than at every poll.
  const woken = useRef<string | null>(null);
  const claimed = claim.data;
  const refetchClaim = claim.refetch;
  useEffect(() => {
    if (!enabled || !claimed || !needsWaking(claimed)) return;
    const key = `${claimed.machine_id}:${claimed.revision}`;
    if (woken.current === key) return;
    woken.current = key;
    rpc.switchServers
      .cloudMachineLifecycle(serverId, claimed.machine_id, 'start', claimed.revision)
      .then(
        () => void refetchClaim(),
        (error: unknown) => setWakeError(error)
      );
  }, [enabled, claimed, serverId, refetchClaim]);

  const state = cloudBuddyMachine({
    claimed,
    claimError: claim.error,
    wakeError,
    machines: machines.data,
    now: Date.now(),
  });

  const retry = useCallback(() => {
    setWakeError(null);
    woken.current = null;
    failures.current = 0;
    if (claimed?.state === 'error') {
      rpc.switchServers
        .cloudMachineLifecycle(serverId, claimed.machine_id, 'retry', claimed.revision)
        .then(
          () => void refetchClaim(),
          (error: unknown) => setWakeError(error)
        );
      return;
    }
    void refetchClaim();
  }, [claimed, serverId, refetchClaim]);

  const refetchMachines = machines.refetch;
  const refresh = useCallback(() => void refetchMachines(), [refetchMachines]);

  return { state, retry, refresh };
}
