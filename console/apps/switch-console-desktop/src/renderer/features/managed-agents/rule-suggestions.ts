import type { RuleSuggestion } from '@switch-console/chat-ui/model/console-links';
import { useCallback, useSyncExternalStore } from 'react';

/**
 * The rule an `agent-rule` link suggested for an agent, held until its owner
 * saves or discards it in the agent's settings. In memory only, and not in the
 * navigation the app restores after a restart: a suggestion belongs to the
 * click that brought it, and must not come back on its own later. A newer
 * link for the same agent replaces it.
 */

const suggestions = new Map<string, RuleSuggestion>();
const listeners = new Set<() => void>();

function keyOf(serverId: string, agentId: string): string {
  return `${serverId}\n${agentId}`;
}

function notify(): void {
  for (const listener of listeners) listener();
}

export function suggestRule(serverId: string, agentId: string, rule: RuleSuggestion): void {
  suggestions.set(keyOf(serverId, agentId), rule);
  notify();
}

export function clearSuggestedRule(serverId: string, agentId: string): void {
  if (suggestions.delete(keyOf(serverId, agentId))) notify();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The rule a link suggested for the agent, or null when there is none. */
export function useSuggestedRule(serverId: string, agentId: string): RuleSuggestion | null {
  const getSnapshot = useCallback(
    () => suggestions.get(keyOf(serverId, agentId)) ?? null,
    [serverId, agentId]
  );
  return useSyncExternalStore(subscribe, getSnapshot);
}
