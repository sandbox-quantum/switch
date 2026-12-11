import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AddressingPolicy } from '../contracts/switch-servers';
import type { RuleSuggestion, RuleSuggestionResult } from '../model/console-links';
import { ownerAndMyAgentsPolicy, ownerOnlyPolicy } from '../model/owner-policy';
import { type AddressingPolicyHost, AddressingPolicySetting } from './addressing-policy-setting';

function hostWith(save: AddressingPolicyHost['save']): AddressingPolicyHost {
  return {
    rooms: [{ id: 'r1', label: 'general' }],
    roomGroups: [],
    users: [{ id: 'ext-1', label: 'alice' }],
    agents: [{ id: 'agent-a', label: 'helper' }],
    choicesLoaded: true,
    canWiden: true,
    unlinkedApps: null,
    onOpenMessagingApps: () => {},
    save,
  };
}

/** The setting as an app holds it: what it saves becomes what it shows. */
function Saving({
  initial,
  save,
}: {
  initial: AddressingPolicy | null;
  save: (policy: AddressingPolicy | null) => void;
}) {
  const [saved, setSaved] = useState(initial);
  return (
    <AddressingPolicySetting
      saved={saved}
      host={hostWith(async (policy) => {
        save(policy);
        setSaved(policy);
      })}
      readOnly={false}
      ownedByViewer
      suggestion={null}
      onSuggestionDone={() => {}}
    />
  );
}

async function choose(label: string) {
  await userEvent.click(screen.getByRole('combobox'));
  await userEvent.click(await screen.findByRole('option', { name: label }));
}

/** Whether `later` comes after `earlier` on the page. */
function follows(earlier: Element, later: Element): boolean {
  return (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
}

const OWNER_ONLY_WIDENS = 'Only its owner can let more people or agents talk to this agent.';

describe('AddressingPolicySetting', () => {
  afterEach(cleanup);

  it('offers the four answers and saves the one picked', async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    render(
      <AddressingPolicySetting
        saved={ownerAndMyAgentsPolicy()}
        host={hostWith(save)}
        readOnly={false}
        ownedByViewer
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    expect(screen.getByText('Who can talk to your agent')).toBeTruthy();
    expect(
      screen.getByText(
        'You, and any agent you own — so one of your agents can hand this one work. Nobody else.'
      )
    ).toBeTruthy();
    expect(screen.getByRole('combobox').textContent).toContain('Me and my agents (default)');
    await userEvent.click(screen.getByRole('combobox'));
    expect((await screen.findAllByRole('option')).map((option) => option.textContent)).toEqual([
      'Me and my agents (default)',
      'Only me',
      'Anyone',
      'Custom rules',
    ]);
    await userEvent.click(screen.getByRole('option', { name: 'Anyone' }));
    expect(save).toHaveBeenCalledWith(null);

    await choose('Only me');
    expect(save).toHaveBeenLastCalledWith(ownerOnlyPolicy());
  });

  it('opens the rule editor on Custom rules and saves the rules', async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    render(<Saving initial={null} save={save} />);
    await choose('Custom rules');
    expect(save).toHaveBeenCalledWith({
      rules: [
        {
          rooms: '*',
          room_groups: '*',
          users: '*',
          agents: '*',
          owner: false,
          owner_agents: false,
        },
      ],
    });
    expect(screen.getByText('Rule 1')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Add rule' })).toBeTruthy();
  });

  it('holds a rule that admits nobody rather than saving it', async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    render(
      <AddressingPolicySetting
        saved={{ rules: [{ rooms: '*', room_groups: '*', users: ['ext-1'], agents: [] }] }}
        host={hostWith(save)}
        readOnly={false}
        ownedByViewer
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('button', { name: 'Remove alice' }));
    expect(save).not.toHaveBeenCalled();
    expect(screen.getByText(/Not saved — a rule admits nobody/)).toBeTruthy();
  });

  it('says why a save failed and keeps the choice on screen', async () => {
    const save = vi.fn(async () => {
      throw new Error('Only the agent’s owner can let more people or agents address it.');
    });
    render(
      <AddressingPolicySetting
        saved={ownerOnlyPolicy()}
        host={hostWith(save)}
        readOnly={false}
        ownedByViewer
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    await choose('Anyone');
    await waitFor(() =>
      expect(
        screen.getByText('Only the agent’s owner can let more people or agents address it.')
      ).toBeTruthy()
    );
    expect(screen.getByRole('combobox').textContent).toContain('Anyone');
  });

  it('speaks of its owner to someone who does not own the agent', async () => {
    render(
      <AddressingPolicySetting
        saved={ownerAndMyAgentsPolicy()}
        // A save still in flight keeps the chosen mode on screen to read its words.
        host={hostWith(vi.fn(() => new Promise<void>(() => {})))}
        readOnly={false}
        ownedByViewer={false}
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    expect(screen.getByText('Who can talk to this agent')).toBeTruthy();
    expect(screen.queryByText('Who can talk to your agent')).toBeNull();
    expect(
      screen.getByText(
        'Its owner, and any agent they own — so one of their agents can hand this one work. Nobody else.'
      )
    ).toBeTruthy();
    expect(screen.getByRole('combobox').textContent).toContain(
      'Its owner and their agents (default)'
    );
    await userEvent.click(screen.getByRole('combobox'));
    expect((await screen.findAllByRole('option')).map((option) => option.textContent)).toEqual([
      'Its owner and their agents (default)',
      'Only its owner',
      'Anyone',
      'Custom rules',
    ]);
    await userEvent.click(screen.getByRole('option', { name: 'Only its owner' }));
    expect(
      screen.getByText('Only its owner, in person. Agents cannot talk to it, including their own.')
    ).toBeTruthy();
  });

  it('names the owner in a rule as its owner to someone else, and as them to the owner', () => {
    const rules: AddressingPolicy = {
      rules: [
        {
          rooms: '*',
          room_groups: '*',
          users: ['ext-1'],
          agents: [],
          owner: true,
          owner_agents: true,
        },
      ],
    };
    const { unmount } = render(
      <AddressingPolicySetting
        saved={rules}
        host={hostWith(vi.fn())}
        readOnly
        ownedByViewer={false}
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    expect(document.body.textContent).toContain('Users: Its owner, alice');
    expect(document.body.textContent).toContain('Agents: Its owner’s agents (any they own)');
    unmount();

    render(
      <AddressingPolicySetting
        saved={rules}
        host={hostWith(vi.fn())}
        readOnly
        ownedByViewer
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    expect(document.body.textContent).toContain('Users: Me (the agent’s owner), alice');
    expect(document.body.textContent).toContain('Agents: My agents (anyone I own)');
  });

  it('shows the policy without a way to change it when read-only', () => {
    render(
      <AddressingPolicySetting
        saved={{ rules: [{ rooms: ['r1'], room_groups: '*', users: ['ext-1'], agents: [] }] }}
        host={hostWith(vi.fn())}
        readOnly
        ownedByViewer
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    expect(screen.getByText('Custom rules')).toBeTruthy();
    expect(document.body.textContent).toContain('Rooms: general');
    expect(document.body.textContent).toContain('Users: alice');
    expect(screen.queryByRole('combobox')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Remove rule' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add rule' })).toBeNull();
  });

  it('adds a rule that lets in the owner and their agents, saved as it is added', async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    render(<Saving initial={ownerOnlyPolicy()} save={save} />);
    await choose('Custom rules');
    fireEvent.click(screen.getByRole('button', { name: 'Add rule' }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(2));
    expect(save).toHaveBeenLastCalledWith({
      rules: [...ownerOnlyPolicy().rules, ...ownerAndMyAgentsPolicy().rules],
    });
  });

  it("leaves the owner's agents out of a new rule for someone who may not let more in", async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    render(
      <AddressingPolicySetting
        saved={{ rules: [{ rooms: ['r1'], room_groups: '*', users: ['ext-1'], agents: [] }] }}
        host={{ ...hostWith(save), canWiden: false }}
        readOnly={false}
        ownedByViewer
        suggestion={null}
        onSuggestionDone={() => {}}
      />
    );
    expect(screen.getByText(/A new rule lets in only its owner/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Add rule' }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0]![0]!.rules[1]).toEqual(ownerOnlyPolicy().rules[0]);
  });
});

describe('a rule a link suggests', () => {
  afterEach(cleanup);

  const SUGGESTED: RuleSuggestion = {
    users: [],
    usernames: ['alice'],
    agents: ['agent-a'],
    anyone: false,
    rooms: ['r1'],
    roomGroups: [],
  };
  const RULE = {
    rooms: ['r1'],
    room_groups: '*',
    users: ['ext-1'],
    agents: ['agent-a'],
    owner: false,
    owner_agents: false,
  };

  function suggesting(
    save: AddressingPolicyHost['save'],
    options: { suggestion?: RuleSuggestionResult; host?: Partial<AddressingPolicyHost> } = {}
  ) {
    const done = vi.fn();
    render(
      <AddressingPolicySetting
        saved={ownerAndMyAgentsPolicy()}
        host={{ ...hostWith(save), ...options.host }}
        readOnly={false}
        ownedByViewer
        suggestion={options.suggestion ?? { ok: true, rule: SUGGESTED }}
        onSuggestionDone={done}
      />
    );
    return done;
  }

  it('is shown on top of the saved policy, marked, and saves nothing by itself', () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    suggesting(save);
    expect(screen.getByRole('region', { name: 'Suggested rule' }).textContent).toContain(
      'This link suggests letting alice and helper talk to it in general. Nothing changes until you save.'
    );
    expect(screen.getByRole('combobox').textContent).toContain('Custom rules');
    expect(screen.getByText('Rule 2').parentElement?.textContent).toContain('Suggested');
    expect(document.activeElement).not.toBe(screen.getByRole('button', { name: 'Save' }));
    expect(save).not.toHaveBeenCalled();
  });

  it("is shown under the setting's title and hint, above its rules", () => {
    suggesting(vi.fn());
    const draft = screen.getByRole('region', { name: 'Suggested rule' });
    expect(follows(screen.getByText('Who can talk to your agent'), draft)).toBe(true);
    expect(follows(screen.getByText(/^Rules say exactly who can talk to it/), draft)).toBe(true);
    expect(follows(draft, screen.getByText('Rule 1'))).toBe(true);
  });

  it('is written, with the saved rules, only when Save is pressed', async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    const done = suggesting(save);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(done).toHaveBeenCalled());
    expect(save).toHaveBeenCalledExactlyOnceWith({
      rules: [...ownerAndMyAgentsPolicy().rules, RULE],
    });
  });

  it('is set aside, with nothing written, on Discard', () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    const done = suggesting(save);
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(done).toHaveBeenCalled();
    expect(save).not.toHaveBeenCalled();
  });

  it('holds changes made to it until Save, and writes them then', async () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    suggesting(save);
    fireEvent.click(screen.getAllByRole('button', { name: 'Remove rule' })[0]!);
    expect(save).not.toHaveBeenCalled();
    expect(screen.getByRole('region', { name: 'Suggested rule' }).textContent).toContain(
      'You changed the suggested rules below.'
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(save).toHaveBeenCalledExactlyOnceWith({ rules: [RULE] }));
  });

  it('keeps the draft and says why when the save is refused', async () => {
    const save = vi.fn(async () => {
      throw new Error('Only the agent’s owner can let more people or agents address it.');
    });
    const done = suggesting(save);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(
      await screen.findByText('Only the agent’s owner can let more people or agents address it.')
    ).toBeTruthy();
    expect(done).not.toHaveBeenCalled();
    expect(screen.getByRole('region', { name: 'Suggested rule' })).toBeTruthy();
  });

  it('waits for what it names to load before it is checked', () => {
    suggesting(vi.fn(), { host: { choicesLoaded: false } });
    expect(screen.getByText('Checking the suggested rule…')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
    expect(screen.getByRole('combobox').textContent).toContain('Me and my agents');
  });

  it('is refused, with every reason and nothing changed, when it names what is not here', () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    const done = suggesting(save, {
      suggestion: {
        ok: true,
        rule: {
          users: ['ext-9'],
          usernames: ['bob'],
          agents: [],
          rooms: [],
          anyone: false,
          roomGroups: [],
        },
      },
    });
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('No chat account with the id "ext-9"');
    expect(alert.textContent).toContain('No chat account named "bob"');
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(done).toHaveBeenCalled();
    expect(save).not.toHaveBeenCalled();
  });

  it('is refused for someone who may not let more in, saying so once, under the title', () => {
    suggesting(vi.fn(), { host: { canWiden: false } });
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain(OWNER_ONLY_WIDENS);
    expect(screen.getAllByText(OWNER_ONLY_WIDENS)).toHaveLength(1);
    expect(follows(screen.getByText('Who can talk to your agent'), alert)).toBe(true);
    expect(follows(screen.getByText(/^You, and any agent you own/), alert)).toBe(true);
  });

  it('is refused, with nothing changed, when the link could not be read', () => {
    const save = vi.fn(async (_policy: AddressingPolicy | null) => {});
    const done = suggesting(save, {
      suggestion: { ok: false, reason: 'This link suggests letting nobody talk to the agent.' },
    });
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('This link suggests letting nobody talk to the agent.');
    expect(follows(screen.getByText('Who can talk to your agent'), alert)).toBe(true);
    expect(screen.getByRole('combobox').textContent).toContain('Me and my agents');
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(done).toHaveBeenCalled();
    expect(save).not.toHaveBeenCalled();
  });
});
