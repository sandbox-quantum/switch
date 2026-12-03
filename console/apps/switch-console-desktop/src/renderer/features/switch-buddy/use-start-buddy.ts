import { useCallback, useEffect, useRef, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { buddyPerson } from './buddy-person';
import { reportBuddyStep } from './buddy-telemetry';
import { createBuddy } from './create-buddy';
import type { ThisComputer } from './use-this-computer';

/**
 * Starting switch-buddy with a provider: the one way Meet switch-buddy's
 * buttons and the provider card both do it.
 *
 * `starting` is the provider being started, from the click until the buddy
 * exists (or the start fails, when it is null again and `error` says why). A
 * provider chosen while this computer is still getting ready is started once
 * it is, and dropped if setting it up fails.
 */
export function useStartBuddy({
  serverId,
  workspaceId,
  computer,
  onCreated,
}: {
  serverId: string;
  workspaceId: string;
  computer: ThisComputer;
  onCreated: (agent: { agentId: string; name: string }) => void;
}) {
  const [starting, setStarting] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [waitingToStart, setWaitingToStart] = useState<string | null>(null);

  const start = async (providerId: string) => {
    setStarting(providerId);
    if (computer.kind !== 'ready') {
      reportBuddyStep('start_queued', providerId, serverId);
      setWaitingToStart(providerId);
      return;
    }
    reportBuddyStep('start', providerId, serverId);
    setError(null);
    try {
      onCreated(
        await createBuddy({
          serverId,
          workspaceId,
          machineId: computer.machine.id,
          provider: providerId,
          person: buddyPerson(serverId),
        })
      );
    } catch (cause) {
      setError(failureText(cause, 'Could not create switch-buddy.'));
      setStarting(null);
    }
  };
  // The effect below starts with the latest closure, which reads the computer as it is now.
  const startRef = useRef(start);
  startRef.current = start;

  useEffect(() => {
    if (waitingToStart === null) return;
    if (computer.kind === 'failed') {
      reportBuddyStep('start_dropped', waitingToStart, serverId);
      setWaitingToStart(null);
      setStarting(null);
      return;
    }
    if (computer.kind !== 'ready') return;
    const providerId = waitingToStart;
    setWaitingToStart(null);
    void startRef.current(providerId);
  }, [computer, waitingToStart, serverId]);

  const clearError = useCallback(() => setError(null), []);
  return { starting, error, start: (providerId: string) => void start(providerId), clearError };
}
