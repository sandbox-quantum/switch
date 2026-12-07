import type { RuleSuggestion } from '@switch-console/chat-ui/model/console-links';
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';

/**
 * The rule an `agent-rule` link suggested for an agent, on its way to the
 * agent's settings. In memory only, and not in the navigation the app
 * restores after a restart: a suggestion belongs to the click that brought
 * it, and must not come back on its own later. The settings take it from
 * here as they show it ({@link useSuggestedRule}), so it lasts while they stay
 * open and is gone once they close. A newer link for the same agent replaces
 * it.
 */

const waiting = new Map<string, RuleSuggestion>();
const listeners = new Set<() => void>();

function keyOf(serverId: string, agentId: string): string {
  return `${serverId}\n${agentId}`;
}

function notify(): void {
  for (const listener of listeners) listener();
}

export function suggestRule(serverId: string, agentId: string, rule: RuleSuggestion): void {
  waiting.set(keyOf(serverId, agentId), rule);
  notify();
}

/** Take the rule waiting for the agent, leaving none: null when there is none. */
export function takeSuggestedRule(serverId: string, agentId: string): RuleSuggestion | null {
  const key = keyOf(serverId, agentId);
  const rule = waiting.get(key) ?? null;
  if (rule === null) return null;
  waiting.delete(key);
  notify();
  return rule;
}

/** Call `listener` whenever a suggestion arrives or is taken. */
export function subscribeToSuggestedRules(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/**
 * The rule a link suggested for the agent while its settings are open, and
 * `done` to drop it once it is saved, discarded or dismissed.
 *
 * The settings take it into their own state, so it goes when they unmount.
 * It is taken in an effect: under StrictMode's mount, unmount and mount
 * again, the state survives the remount and the second take finds nothing.
 */
export function useSuggestedRule(
  serverId: string,
  agentId: string
): { suggestion: RuleSuggestion | null; done: () => void } {
  const key = keyOf(serverId, agentId);
  const arrived = useSyncExternalStore(
    subscribeToSuggestedRules,
    useCallback(() => waiting.get(key) ?? null, [key])
  );
  const [held, setHeld] = useState<{ key: string; rule: RuleSuggestion } | null>(null);
  // Settings that now show another agent drop the one they held.
  if (held !== null && held.key !== key) setHeld(null);

  useEffect(() => {
    if (arrived === null) return;
    const rule = takeSuggestedRule(serverId, agentId);
    if (rule !== null) setHeld({ key, rule });
  }, [arrived, key, serverId, agentId]);

  const done = useCallback(() => setHeld(null), []);
  return { suggestion: held?.rule ?? null, done };
}
