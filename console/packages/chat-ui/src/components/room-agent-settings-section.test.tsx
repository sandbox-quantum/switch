import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RoomAgentSettingsSection } from './room-agent-settings-section';

afterEach(cleanup);

const agents = [
  { id: 'a-1', name: 'Buddy', mark: <span data-testid="mark-a-1" /> },
  { id: 'a-2', name: 'Triage', mark: <span data-testid="mark-a-2" /> },
];

function host(setAgentRoomSettings = vi.fn(() => Promise.resolve({} as never))) {
  return { setAgentRoomSettings, describe: (_cause: unknown, fallback: string) => fallback };
}

const buddySettings = {
  'a-1': {
    model: 'opus',
    advanced_config: { effort: 'high', maxTurns: 3 },
    instructions: 'Review carefully.',
  },
};

describe('RoomAgentSettingsSection', () => {
  it('lists what each agent with settings of its own runs with in the room', () => {
    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={buddySettings}
        editable={[]}
        host={host()}
      />
    );
    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    expect(buddy.getByTestId('mark-a-1')).toBeInTheDocument();
    expect(buddy.getByText('opus')).toBeInTheDocument();
    expect(buddy.getByText('high')).toBeInTheDocument();
    expect(buddy.getByText('Review carefully.')).toBeInTheDocument();
    expect(buddy.queryByRole('button', { name: 'Edit' })).toBeNull();
    expect(screen.queryByRole('listitem', { name: 'Triage' })).toBeNull();
  });

  it('says so when every agent runs in the room as it does everywhere', () => {
    render(<RoomAgentSettingsSection agents={agents} settings={{}} editable={[]} host={host()} />);
    expect(screen.getByText('Every agent runs here as it does everywhere.')).toBeInTheDocument();
  });

  it('saves an edit whole, keeping the advanced settings the form does not show', async () => {
    const set = vi.fn(() => Promise.resolve({} as never));
    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={buddySettings}
        editable={['a-1']}
        host={host(set)}
      />
    );
    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    fireEvent.click(buddy.getByRole('button', { name: 'Edit' }));
    fireEvent.change(buddy.getByLabelText('Buddy’s model in this room'), {
      target: { value: 'haiku' },
    });
    fireEvent.change(buddy.getByLabelText('Buddy’s effort in this room'), {
      target: { value: '' },
    });
    fireEvent.click(buddy.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(set).toHaveBeenCalledWith('a-1', {
        model: 'haiku',
        advanced_config: { maxTurns: 3 },
        instructions: 'Review carefully.',
      })
    );
  });

  it('offers an agent with nothing set to whoever may change it, and resets one that has', async () => {
    const set = vi.fn(() => Promise.resolve({} as never));
    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={buddySettings}
        editable={['a-1', 'a-2']}
        host={host(set)}
      />
    );
    const triage = within(screen.getByRole('listitem', { name: 'Triage' }));
    expect(triage.getByRole('button', { name: 'Set for this room' })).toBeInTheDocument();

    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    fireEvent.click(buddy.getByRole('button', { name: 'Edit' }));
    fireEvent.click(buddy.getByRole('button', { name: 'Reset to its own' }));

    await waitFor(() => expect(set).toHaveBeenCalledWith('a-1', {}));
  });

  it('says why in the server’s words when a change is refused', async () => {
    const refused = {
      setAgentRoomSettings: vi.fn(() => Promise.reject(new Error('no'))),
      describe: () => 'Nothing was changed: a room cannot change that.',
    };
    render(
      <RoomAgentSettingsSection agents={agents} settings={{}} editable={['a-2']} host={refused} />
    );
    const triage = within(screen.getByRole('listitem', { name: 'Triage' }));
    fireEvent.click(triage.getByRole('button', { name: 'Set for this room' }));
    fireEvent.click(triage.getByRole('button', { name: 'Save' }));

    expect(await triage.findByRole('alert')).toHaveTextContent(
      'Nothing was changed: a room cannot change that.'
    );
  });
});
