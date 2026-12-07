import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AddressingPolicy } from '../contracts/switch-servers';
import { ownerAndMyAgentsPolicy, ownerOnlyPolicy } from '../model/owner-policy';
import { type AddressingPolicyHost, AddressingPolicySetting } from './addressing-policy-setting';

function hostWith(save: AddressingPolicyHost['save']): AddressingPolicyHost {
  return {
    rooms: [{ id: 'r1', label: 'general' }],
    roomGroups: [],
    users: [{ id: 'ext-1', label: 'alice' }],
    agents: [{ id: 'agent-a', label: 'helper' }],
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
    />
  );
}

async function choose(label: string) {
  await userEvent.click(screen.getByRole('combobox'));
  await userEvent.click(await screen.findByRole('option', { name: label }));
}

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
      />
    );
    expect(document.body.textContent).toContain('Users: Its owner, alice');
    expect(document.body.textContent).toContain('Agents: Its owner’s agents (any they own)');
    unmount();

    render(
      <AddressingPolicySetting saved={rules} host={hostWith(vi.fn())} readOnly ownedByViewer />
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
});
