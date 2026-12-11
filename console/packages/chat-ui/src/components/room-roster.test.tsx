import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { type RosterAgent, type RosterFold, type RosterPerson, RoomRoster } from './room-roster';

function agent(overrides: Partial<RosterAgent> = {}): RosterAgent {
  return {
    id: 'a1',
    label: 'Triage',
    uniqueName: null,
    mark: <span data-testid="mark" />,
    status: 'disconnected',
    roles: [],
    open: null,
    roomSettings: [],
    joinEvents: null,
    remove: null,
    ...overrides,
  };
}

function fold<Row>(title: string, rows: Row[]): RosterFold<Row> {
  return {
    title,
    count: rows.length,
    onAdd: null,
    addLabel: `Add ${title}`,
    rows,
    empty: null,
    notes: [],
  };
}

function renderRoster(agents: RosterAgent[], addParticipants: (() => void) | null = null) {
  return render(
    <RoomRoster
      addParticipants={addParticipants}
      agents={fold('Agents', agents)}
      people={fold<RosterPerson>('People', [])}
      admins={null}
      describe={(_cause, fallback) => fallback}
      dialog={null}
    />
  );
}

afterEach(cleanup);

describe('RoomRoster', () => {
  it('shows an agent’s presence as its dot alone, with the words kept for screen readers and hover', () => {
    renderRoster([agent()]);
    const agents = within(screen.getByRole('region', { name: 'Agents' }));
    const label = agents.getByText(/Disconnected/);
    expect(label).toHaveClass('sr-only');
    expect(agents.getByTitle('Disconnected')).toContainElement(agents.getByTestId('mark'));
  });

  it('says what an agent runs with in this room in place of its own settings', () => {
    renderRoster([agent({ roomSettings: ['model opus', 'effort high'] })]);
    const agents = within(screen.getByRole('region', { name: 'Agents' }));
    expect(agents.getByText('In this room: model opus · effort high')).toBeInTheDocument();
  });

  it('says nothing about the room for an agent that runs there as it does everywhere', () => {
    renderRoster([agent()]);
    expect(screen.queryByText(/In this room/)).toBeNull();
  });

  it('draws no presence words for an agent that is here', () => {
    renderRoster([agent({ status: 'live' })]);
    const agents = within(screen.getByRole('region', { name: 'Agents' }));
    expect(agents.queryByText(/Status unknown/)).toBeNull();
    expect(agents.queryByTitle(/./)).toBeNull();
    expect(agents.getByText('Triage')).toBeInTheDocument();
  });

  it('keeps a line for the roles an agent holds', () => {
    renderRoster([agent({ roles: ['reviewer', 'triager'] })]);
    const agents = within(screen.getByRole('region', { name: 'Agents' }));
    const roles = agents.getByText('reviewer · triager');
    expect(roles).not.toHaveClass('sr-only');
    expect(roles.textContent).not.toContain('Disconnected');
  });

  it('offers adding participants when the app passes it', () => {
    const add = vi.fn();
    renderRoster([agent()], add);
    fireEvent.click(screen.getByRole('button', { name: 'Add participants' }));
    expect(add).toHaveBeenCalledOnce();
  });

  it('has no Add participants button without it', () => {
    renderRoster([agent()]);
    expect(screen.queryByRole('button', { name: 'Add participants' })).toBeNull();
  });
});
