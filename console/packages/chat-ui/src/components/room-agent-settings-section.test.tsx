import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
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

const fields = [
  {
    key: 'effort',
    label: 'Effort',
    type: 'select',
    options: [
      { value: '', label: 'Inherit' },
      { value: 'low', label: 'low' },
      { value: 'high', label: 'high' },
    ],
  },
  { key: 'variant', label: 'Reasoning variant', type: 'text' },
  { key: 'maxTurns', label: 'Max turns', type: 'number' },
  { key: 'background', label: 'Always run in background', type: 'boolean' },
];

const buddySettings = {
  'a-1': {
    model: 'opus',
    advanced_config: { effort: 'high', maxTurns: 3, background: true },
    instructions: 'Review carefully.',
  },
};

describe('RoomAgentSettingsSection', () => {
  it('lists what each agent with settings of its own runs with in the room', () => {
    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={buddySettings}
        fields={{}}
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
    render(<RoomAgentSettingsSection agents={agents} settings={{}} fields={{}} host={host()} />);
    expect(screen.getByText('Every agent runs here as it does everywhere.')).toBeInTheDocument();
  });

  it('saves an edit whole: a choice kept, text set, a number cleared, the rest untouched', async () => {
    const set = vi.fn(() => Promise.resolve({} as never));
    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={buddySettings}
        fields={{ 'a-1': fields }}
        host={host(set)}
      />
    );
    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    fireEvent.click(buddy.getByRole('button', { name: 'Edit' }));
    fireEvent.change(buddy.getByLabelText('Buddy’s model in this room'), {
      target: { value: 'haiku' },
    });
    expect(buddy.getByLabelText('Buddy’s Effort in this room')).toHaveTextContent('high');
    fireEvent.change(buddy.getByLabelText('Buddy’s Reasoning variant in this room'), {
      target: { value: 'deep' },
    });
    fireEvent.change(buddy.getByLabelText('Buddy’s Max turns in this room'), {
      target: { value: '' },
    });
    fireEvent.click(buddy.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(set).toHaveBeenCalledWith('a-1', {
        model: 'haiku',
        advanced_config: { effort: 'high', background: true, variant: 'deep' },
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
        fields={{ 'a-1': fields, 'a-2': fields }}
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
      <RoomAgentSettingsSection
        agents={agents}
        settings={{}}
        fields={{ 'a-2': fields }}
        host={refused}
      />
    );
    const triage = within(screen.getByRole('listitem', { name: 'Triage' }));
    fireEvent.click(triage.getByRole('button', { name: 'Set for this room' }));
    fireEvent.click(triage.getByRole('button', { name: 'Save' }));

    expect(await triage.findByRole('alert')).toHaveTextContent(
      'Nothing was changed: a room cannot change that.'
    );
  });

  it('offers provider and model dropdowns for a direct agent with advertised models', async () => {
    const set = vi.fn(() => Promise.resolve({} as never));
    const directModels = {
      'a-1': [
        {
          name: 'gemini-4-hydrogen',
          description: 'Default Gemini',
          provider: 'gemini',
          display_name: 'Gemini 4 Hydrogen',
        },
        {
          name: 'gemini-4-neon',
          description: 'Fast Gemini',
          provider: 'gemini',
          display_name: 'Gemini 4 Neon',
        },
        {
          name: 'gpt-5',
          description: 'OpenAI GPT-5',
          provider: 'openai',
          display_name: 'GPT-5',
        },
      ],
    };

    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={{ 'a-1': { provider: 'gemini', model: 'gemini-4-hydrogen' } }}
        fields={{ 'a-1': [] }}
        models={directModels}
        host={host(set)}
      />
    );

    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    expect(buddy.getByText('gemini')).toBeInTheDocument();
    expect(buddy.getByText('Gemini 4 Hydrogen')).toBeInTheDocument();

    fireEvent.click(buddy.getByRole('button', { name: 'Edit' }));
    expect(buddy.getByLabelText('Buddy’s provider in this room')).toHaveTextContent('gemini');
    expect(buddy.getByLabelText('Buddy’s model in this room')).toHaveTextContent(
      'Gemini 4 Hydrogen'
    );

    await userEvent.click(buddy.getByLabelText('Buddy’s model in this room'));
    await userEvent.click(await screen.findByRole('option', { name: 'Gemini 4 Neon' }));

    fireEvent.change(buddy.getByLabelText('Buddy’s instructions in this room'), {
      target: { value: 'Be concise.' },
    });
    fireEvent.click(buddy.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(set).toHaveBeenCalledWith('a-1', {
        provider: 'gemini',
        model: 'gemini-4-neon',
        advanced_config: {},
        instructions: 'Be concise.',
      })
    );
  });

  it('clears an incompatible model when switching provider for a direct agent', async () => {
    const set = vi.fn(() => Promise.resolve({} as never));
    const directModels = {
      'a-1': [
        {
          name: 'gemini-4-hydrogen',
          description: 'Default Gemini',
          provider: 'gemini',
          display_name: 'Gemini 4 Hydrogen',
        },
        {
          name: 'gpt-5',
          description: 'OpenAI GPT-5',
          provider: 'openai',
          display_name: 'GPT-5',
        },
      ],
    };

    render(
      <RoomAgentSettingsSection
        agents={agents}
        settings={{ 'a-1': { provider: 'gemini', model: 'gemini-4-hydrogen' } }}
        fields={{ 'a-1': [] }}
        models={directModels}
        host={host(set)}
      />
    );

    const buddy = within(screen.getByRole('listitem', { name: 'Buddy' }));
    fireEvent.click(buddy.getByRole('button', { name: 'Edit' }));

    await userEvent.click(buddy.getByLabelText('Buddy’s provider in this room'));
    await userEvent.click(await screen.findByRole('option', { name: 'openai' }));

    expect(buddy.getByLabelText('Buddy’s model in this room')).toHaveTextContent('The agent’s own');

    await userEvent.click(buddy.getByLabelText('Buddy’s model in this room'));
    await userEvent.click(await screen.findByRole('option', { name: 'GPT-5' }));
    fireEvent.click(buddy.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(set).toHaveBeenCalledWith('a-1', {
        provider: 'openai',
        model: 'gpt-5',
        advanced_config: {},
        instructions: null,
      })
    );
  });
});
