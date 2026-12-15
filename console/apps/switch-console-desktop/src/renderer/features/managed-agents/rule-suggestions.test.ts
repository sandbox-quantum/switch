import type { RuleSuggestion } from '@switch-console/chat-ui/model/console-links';
import { makeAutoObservable } from 'mobx';
import { describe, expect, it, vi } from 'vitest';
import type { ViewId, WrapParams } from '@renderer/app/view-registry';
import type { NavigationStore } from '@renderer/lib/stores/navigation-store';
import { subscribeToSuggestedRules, suggestRule, takeSuggestedRule } from './rule-suggestions';

/** Stands in for the app's navigation: where the window is, and moving it. */
const navigation = makeAutoObservable({
  currentViewId: 'noServer' as ViewId,
  viewParamsStore: {} as NavigationStore['viewParamsStore'],
  navigate<T extends ViewId>(viewId: T, params: WrapParams<T>) {
    this.currentViewId = viewId;
    this.viewParamsStore = { ...this.viewParamsStore, [viewId]: params };
  },
});

function rule(...agents: string[]): RuleSuggestion {
  return { users: [], usernames: [], agents, rooms: [], anyone: false, roomGroups: [] };
}

function openSettings(agentId: string): void {
  navigation.navigate('managedAgent', {
    serverId: 'srv-1',
    agentId,
    name: agentId,
    section: 'settings',
  });
}

describe('rule suggestions', () => {
  it('holds a suggestion for the agent on the server it was made for, until it is taken', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);

    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-1'));
    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('replaces an older suggestion for the same agent with the newer one', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    suggestRule('srv-1', 'a-1', rule('b-2'), navigation);

    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-2'));
    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('keeps one agent’s suggestion apart from another’s, and one server’s from another’s', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    suggestRule('srv-1', 'a-2', rule('b-2'), navigation);
    suggestRule('srv-2', 'a-1', rule('b-3'), navigation);

    expect(takeSuggestedRule('srv-2', 'a-1')).toEqual(rule('b-3'));
    expect(takeSuggestedRule('srv-1', 'a-2')).toEqual(rule('b-2'));
    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-1'));
    expect(takeSuggestedRule('srv-2', 'a-2')).toBeNull();
  });

  it('tells its listeners when a suggestion arrives or is taken, until they unsubscribe', () => {
    const listener = vi.fn();
    const unsubscribe = subscribeToSuggestedRules(listener);

    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    expect(listener).toHaveBeenCalledTimes(1);
    takeSuggestedRule('srv-1', 'a-1');
    expect(listener).toHaveBeenCalledTimes(2);
    // Nothing was waiting, so nothing changed.
    takeSuggestedRule('srv-1', 'a-1');
    expect(listener).toHaveBeenCalledTimes(2);

    unsubscribe();
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    expect(listener).toHaveBeenCalledTimes(2);
    takeSuggestedRule('srv-1', 'a-1');
  });

  it('withdraws a suggestion not yet taken once the window leaves the settings, for good', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    openSettings('a-1');
    navigation.navigate('serverAgents', { serverId: 'srv-1' });
    openSettings('a-1');

    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('withdraws it when the window moves to another section of the agent’s page', () => {
    openSettings('a-1');
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    navigation.navigate('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'a-1',
      roomId: 'chat-1',
    });

    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('keeps it while the window stays on the settings, whatever else moves', () => {
    openSettings('a-1');
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    // The link opens the settings it is already on.
    openSettings('a-1');
    navigation.navigate('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'a-1',
      section: 'settings',
      roomId: 'chat-1',
    });

    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-1'));
  });

  it('keeps a newer suggestion that replaced an older one, until the window leaves', () => {
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    openSettings('a-1');
    suggestRule('srv-1', 'a-1', rule('b-2'), navigation);
    openSettings('a-1');

    expect(takeSuggestedRule('srv-1', 'a-1')).toEqual(rule('b-2'));

    suggestRule('srv-1', 'a-1', rule('b-3'), navigation);
    navigation.navigate('serverAgents', { serverId: 'srv-1' });
    expect(takeSuggestedRule('srv-1', 'a-1')).toBeNull();
  });

  it('withdraws only what is still waiting, for the agent whose settings the window left', () => {
    openSettings('a-1');
    suggestRule('srv-1', 'a-1', rule('b-1'), navigation);
    takeSuggestedRule('srv-1', 'a-1');
    suggestRule('srv-1', 'a-2', rule('b-2'), navigation);
    const listener = vi.fn();
    const unsubscribe = subscribeToSuggestedRules(listener);

    // Off a-1's settings, whose suggestion was taken, onto a-2's.
    openSettings('a-2');
    expect(listener).not.toHaveBeenCalled();

    navigation.navigate('serverAgents', { serverId: 'srv-1' });
    expect(listener).toHaveBeenCalledTimes(1);
    expect(takeSuggestedRule('srv-1', 'a-2')).toBeNull();
    unsubscribe();
  });
});
