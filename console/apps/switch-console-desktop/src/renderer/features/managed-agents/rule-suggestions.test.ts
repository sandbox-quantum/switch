import type { RuleSuggestion } from '@switch-console/chat-ui/model/console-links';
import { describe, expect, it, vi } from 'vitest';
import { subscribeToSuggestedRules, suggestRule, takeSuggestedRule } from './rule-suggestions';

function rule(...agents: string[]): RuleSuggestion {
  return { users: [], usernames: [], agents, rooms: [] };
}

describe('rule suggestions', () => {
  it('holds a suggestion for the agent on the server it was made for, until it is taken', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'));

    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-1'));
    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('replaces an older suggestion for the same agent with the newer one', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'));
    suggestRule('srv-1', 'a-1', rule('b-2'));

    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-2'));
    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('keeps one agent’s suggestion apart from another’s, and one server’s from another’s', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'));
    suggestRule('srv-1', 'a-2', rule('b-2'));
    suggestRule('srv-2', 'a-1', rule('b-3'));

    expect(takeSuggestedRule('srv-2', 'a-1')).toEqual(rule('b-3'));
    expect(takeSuggestedRule('srv-1', 'a-2')).toEqual(rule('b-2'));
    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-1'));
    expect(takeSuggestedRule('srv-2', 'a-2')).toBeNull();
  });

  it('tells its listeners when a suggestion arrives or is taken, until they unsubscribe', () => {
    const listener = vi.fn();
    const unsubscribe = subscribeToSuggestedRules(listener);

    suggestRule('srv-1', 'a-1', rule('b-1'));
    expect(listener).toHaveBeenCalledTimes(1);
    takeSuggestedRule('srv-1', 'a-1');
    expect(listener).toHaveBeenCalledTimes(2);
    // Nothing was waiting, so nothing changed.
    takeSuggestedRule('srv-1', 'a-1');
    expect(listener).toHaveBeenCalledTimes(2);

    unsubscribe();
    suggestRule('srv-1', 'a-1', rule('b-1'));
    expect(listener).toHaveBeenCalledTimes(2);
    takeSuggestedRule('srv-1', 'a-1');
  });
});
