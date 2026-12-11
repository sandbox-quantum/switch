import { type QueryClient, useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { MachineProvider, OwnedMachine } from '@shared/core/managed-agents/managed-agents';

/**
 * This computer as a machine of the workspace, for the buddy to run on.
 *
 * `off`: it does not run managed agents for the workspace, and stays so
 * until switch-buddy is started on it (`turnOn`, from `useThisComputer`).
 * `starting`: being enrolled, or enrolled and not yet reported to Switch.
 * `failed`: it could not be set up, or its machines could not be read;
 * `error` says why, and nothing pretends the providers are known. `retry`
 * tries again.
 */
export type ThisComputer =
  | { kind: 'off' }
  | { kind: 'starting' }
  | { kind: 'ready'; machine: OwnedMachine }
  | { kind: 'failed'; error: string };

/**
 * One setup per server at a time: a second enrolment started while the first
 * runs would be refused as a duplicate.
 */
const settingUp = new Map<string, Promise<void>>();

function turnOnThisComputer(serverId: string, workspaceId: string): Promise<void> {
  const running = settingUp.get(serverId);
  if (running) return running;
  const attempt = (async () => {
    const overview = await rpc.embeddedController.getOverview({ serverId, workspaceId });
    if (overview.unsupportedReason) throw new Error(overview.unsupportedReason);
    if (overview.enrollment === null)
      await rpc.embeddedController.enable({ serverId, workspaceId });
  })().finally(() => settingUp.delete(serverId));
  settingUp.set(serverId, attempt);
  return attempt;
}

const NO_PROVIDERS: MachineProvider[] = [];

/**
 * How long the buddy pages wait for a provider's check before saying it has
 * not come back, with a way to check again: a check that never ends must not
 * leave a spinner with nothing to press.
 */
export const PROVIDER_CHECK_PATIENCE_MS = 45_000;

/** Where Console's own check of this computer's providers is kept, provider by provider. */
export const PRECHECK_KEY = ['provider-precheck'];

/**
 * What Console's own check has found, over what it found before: a provider
 * stays as it was last found until a check says otherwise, as checking again
 * writes its results one by one.
 */
export async function readPrecheck(queryClient: QueryClient): Promise<MachineProvider[]> {
  const found = (await rpc.embeddedController.precheckedProviders()) ?? [];
  const before = queryClient.getQueryData<MachineProvider[]>(PRECHECK_KEY) ?? [];
  return [...before.filter((old) => !found.some((now) => now.provider === old.provider)), ...found];
}

/** A provider whose check has not come back. */
export function unchecked(provider: MachineProvider): boolean {
  return provider.problem === 'login not checked yet';
}

/**
 * Where each provider stands on this computer: as its controller reports it
 * to Switch, which is what Switch checks before creating an agent, and as
 * Console's own check found it for those the controller has not reported or
 * checked yet. Null while neither has said anything.
 */
export function thisComputerProviders(
  reported: readonly MachineProvider[],
  prechecked: readonly MachineProvider[]
): MachineProvider[] | null {
  const merged = [
    ...reported.map((entry) => {
      const found = prechecked.find((other) => other.provider === entry.provider);
      return unchecked(entry) && found && !unchecked(found) ? found : entry;
    }),
    ...prechecked.filter((found) => !reported.some((entry) => entry.provider === found.provider)),
  ];
  return merged.length > 0 ? merged : null;
}

/**
 * Whether this computer runs managed agents for the workspace, where each
 * provider stands on it (`providers`), and what it reports once it runs them.
 *
 * Where each provider stands needs no controller: Console checks the CLIs on
 * this computer itself (`precheckProviders`, also started as onboarding
 * opens), and goes by that until the controller reports. A provider found
 * once is not checked again by itself; `recheck` checks them all again, as
 * after the person signed in to one.
 *
 * The buddy runs here unless the server puts it on the person's Switch Cloud
 * box, but this hook never turns the computer on by itself: the pages that
 * use it open from links too, and making the computer a machine lets the
 * server run agents on it. `turnOn` does, as switch-buddy is started here.
 */
export function useThisComputer(serverId: string, workspaceId: string) {
  const queryClient = useQueryClient();
  const [setupError, setSetupError] = useState<string | null>(null);
  const [enrolled, setEnrolled] = useState<boolean | null>(null);
  // Bumped by `retry`, to read this computer again after a failure.
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setSetupError(null);
    void (async () => {
      try {
        const overview = await rpc.embeddedController.getOverview({ serverId, workspaceId });
        if (overview.unsupportedReason) throw new Error(overview.unsupportedReason);
        if (!cancelled) setEnrolled(overview.enrollment !== null);
      } catch (cause) {
        if (!cancelled)
          setSetupError(failureText(cause, 'Could not check whether this computer runs agents.'));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [serverId, workspaceId, attempt]);

  const turnOn = useCallback(async () => {
    setSetupError(null);
    setEnrolled(true);
    try {
      await turnOnThisComputer(serverId, workspaceId);
      await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, serverId] });
    } catch (cause) {
      setSetupError(failureText(cause, 'Could not set this computer up to run agents.'));
    }
  }, [serverId, workspaceId, queryClient]);

  const machines = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, serverId, 'machines', workspaceId],
    queryFn: () => rpc.managedAgents.machines(serverId),
    // Quick while this computer has not reported yet, then at an easy pace.
    refetchInterval: (query) =>
      (thisComputerIn(query.state.data)?.providers.length ?? 0) > 0 ? 10_000 : 2_000,
  });
  const machine = thisComputerIn(machines.data);
  const reported = machine?.providers ?? NO_PROVIDERS;
  const controllerReports = reported.length > 0;

  // Console's own check of the providers: what the page goes by for any the
  // controller has not reported or checked yet. Started here too, for a page
  // opened from the app rather than from onboarding; it does not run again
  // while its last checks are fresh.
  useEffect(() => {
    void rpc.embeddedController.precheckProviders();
  }, []);
  const precheck = useQuery({
    queryKey: PRECHECK_KEY,
    queryFn: () => readPrecheck(queryClient),
    enabled: !controllerReports || reported.some(unchecked),
    refetchInterval: 1_000,
  });
  const prechecked = precheck.data;
  const providers = useMemo(
    () => thisComputerProviders(reported, prechecked ?? []),
    [reported, prechecked]
  );

  /**
   * Has this computer check every provider again now and reads the result:
   * through its controller where that reports to Switch, else with Console's
   * own check. Resolves to a line saying when the check found nothing ready
   * that was not before, or null when something changed.
   */
  // The query results are new objects on every render; their refetch is stable.
  const refetchMachines = machines.refetch;
  const refetchPrecheck = precheck.refetch;
  const recheck = useCallback(async (): Promise<string | null> => {
    const before = readyIn(providers);
    let after: number;
    if (controllerReports) {
      await rpc.embeddedController.recheckProviders(serverId);
      after = readyIn(thisComputerIn((await refetchMachines()).data)?.providers ?? null);
    } else {
      await rpc.embeddedController.precheckProvidersAgain();
      after = readyIn((await refetchPrecheck()).data ?? null);
    }
    return after > before
      ? null
      : 'Checked just now: nothing new is signed in yet. Finish signing in, then check again.';
  }, [serverId, providers, controllerReports, refetchMachines, refetchPrecheck]);

  // Machines that could not be read at all (the server unreachable, the
  // session gone) are a failure to say, not a spinner that never ends; a
  // read that fails after one worked keeps what it last had.
  const readError =
    machines.data === undefined && machines.error
      ? failureText(machines.error, 'Could not reach Switch to check this computer.')
      : null;
  const state = thisComputerState(setupError ?? readError, enrolled, machines.data);
  const { refetch } = machines;
  const retry = useCallback(() => {
    setAttempt((n) => n + 1);
    void refetch();
  }, [refetch]);
  return { state, providers, recheck, retry, turnOn };
}

/** This computer as the buddy pages follow it (`useThisComputer`). */
export type ThisComputerFollowed = ReturnType<typeof useThisComputer>;

/**
 * Where this computer stands, from why setting it up failed (null when it
 * did not), whether it is enrolled (null until known) and the workspace's
 * machines as last read: null when the server runs no managed agents,
 * undefined before the first read. Ready once this computer is among them
 * and has reported its providers, even if setting it up said it failed: a
 * setup that timed out may still have worked, and the report is what Switch
 * checks.
 */
export function thisComputerState(
  setupError: string | null,
  enrolled: boolean | null,
  machines: OwnedMachine[] | null | undefined
): ThisComputer {
  const machine = thisComputerIn(machines);
  if (machine && machine.providers.length > 0) return { kind: 'ready', machine };
  if (setupError) return { kind: 'failed', error: setupError };
  if (machines === null)
    return {
      kind: 'failed',
      error: 'This server does not run managed agents, so switch-buddy cannot be set up here.',
    };
  if (enrolled === false && machine === null) return { kind: 'off' };
  return { kind: 'starting' };
}

/** How many of `providers` are ready. */
function readyIn(providers: readonly MachineProvider[] | null): number {
  return providers?.filter((provider) => provider.ready).length ?? 0;
}

/** This computer among the workspace's machines, once it is one. */
export function thisComputerIn(machines: OwnedMachine[] | null | undefined): OwnedMachine | null {
  return machines?.find((m) => m.local?.kind === 'this-computer') ?? null;
}
