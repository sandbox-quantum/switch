import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { RoomAgentSettingsSection } from './room-agent-settings-section';

afterEach(cleanup);

const agents = [
  { id: 'a-1', name: 'Buddy', mark: <span data-testid="mark-a-1" /> },
  { id: 'a-2', name: 'Triage', mark: <span data-testid="mark-a-2" /> },
];

describe('RoomAgentSettingsSection', () => {
  it('lists what each agent with settings of its own runs with in the room', () => {
    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={{
          'a-1': {
            model: 'opus',
            advanced_config: { effort: 'high' },
            instructions: 'Review carefully.',
          },
        }}
      />
    );
    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    expect(buddy.getByTestId('mark-a-1')).toBeInTheDocument();
    expect(buddy.getByText('opus')).toBeInTheDocument();
    expect(buddy.getByText('high')).toBeInTheDocument();
    expect(buddy.getByText('Review carefully.')).toBeInTheDocument();
    expect(screen.queryByRole('listitem', { name: 'Triage' })).toBeNull();
  });

  it('says so when every agent runs in the room as it does everywhere', () => {
    render(<RoomAgentSettingsSection agents={agents} settings={{}} />);
    expect(screen.getByText('Every agent runs here as it does everywhere.')).toBeInTheDocument();
  });
});
