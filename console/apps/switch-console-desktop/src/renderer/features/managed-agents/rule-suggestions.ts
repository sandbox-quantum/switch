import type { RuleSuggestion } from '@switch-console/chat-ui/model/console-links';
import { reaction } from 'mobx';
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import type { NavigationStore } from '@renderer/lib/stores/navigation-store';

/**
 * The rule an `agent-rule` link suggested for an agent, on its way to the
 * agent's settings. In memory only, and not in the navigation the app
 * restores after a restart: a suggestion belongs to the click that brought
 * it, and must not come back on its own later. The settings take it from
 * here as they show it ({@link useSuggestedRule}), so it lasts while they stay
 * open and is gone once they close. One they never took, because the window
 * moved on while the page was still loading, is withdrawn as it moves. A
 * newer link for the same agent replaces it.
 */

const waiting = new Map<string, RuleSuggestion>();
const listeners = new Set<() => void>();

function keyOf(serverId: string, agentId: string): string {
  return `${serverId}\n${agentId}`;
}

function notify(): void {
  for (const listener of listeners) listener();
}

type Navigation = Pick<NavigationStore, 'currentViewId' | 'viewParamsStore'>;

/**
 * Where the window is: the view on screen and, on an agent's page, the agent
 * and the section showing. Which chat the page remembers does not count.
 */
function place({ currentViewId, viewParamsStore }: Navigation): string {
  const agent = viewParamsStore.managedAgent;
  if (currentViewId !== 'managedAgent' || agent === undefined) return currentViewId;
  return JSON.stringify([agent.serverId, agent.agentId, agent.section ?? null]);
}

/**
 * Leave `rule` waiting for the agent's settings, which the link goes on to
 * open in `navigation`. The first time the window moves anywhere but those
 * settings, it is withdrawn unless they have taken it, so settings opened
 * later find nothing. Moving onto them keeps it, whether at once or once the
 * person agrees to leave unsaved changes behind.
 */
export function suggestRule(
  serverId: string,
  agentId: string,
  rule: RuleSuggestion,
  navigation: Navigation
): void {
  const key = keyOf(serverId, agentId);
  waiting.set(key, rule);
  notify();
  const settings = JSON.stringify([serverId, agentId, 'settings']);
  const stop = reaction(
    () => place(navigation),
    (now) => {
      if (now === settings) return;
      stop();
      if (waiting.delete(key)) notify();
    }
  );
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
