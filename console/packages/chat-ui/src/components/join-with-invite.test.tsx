import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JoinWithInvite } from './join-with-invite';

function telemetry() {
  return { pageShown: vi.fn(), done: vi.fn(), failed: vi.fn(), refused: vi.fn() };
}

function renderCard(onJoin = vi.fn(async (_token: string) => {})) {
  const reports = telemetry();
  render(<JoinWithInvite onJoin={onJoin} telemetry={reports} />);
  return { onJoin, reports };
}

const field = () => screen.getByLabelText('Invite link');
const join = () => screen.getByRole('button', { name: 'Join with invite' });

afterEach(cleanup);

describe('JoinWithInvite', () => {
  it('joins with the token from a pasted link', async () => {
    const { onJoin, reports } = renderCard();
    expect(join()).toBeDisabled();
    fireEvent.change(field(), {
      target: { value: 'https://switch.example.com/invite#token=abc123' },
    });
    fireEvent.click(join());
    await waitFor(() => expect(onJoin).toHaveBeenCalledWith('abc123'));
    expect(reports.done).toHaveBeenCalledWith('invite_link_entered');
  });

  it('refuses something that is not an invite link, and clears that as the person types', async () => {
    const { onJoin, reports } = renderCard();
    fireEvent.change(field(), { target: { value: 'please let me in' } });
    fireEvent.click(join());
    expect(await screen.findByText("That doesn't look like an invite link.")).toBeInTheDocument();
    expect(onJoin).not.toHaveBeenCalled();
    expect(reports.refused).toHaveBeenCalledWith('invite_link_entered');

    fireEvent.change(field(), { target: { value: 'abc123' } });
    expect(screen.queryByText("That doesn't look like an invite link.")).toBeNull();
  });

  it('says so when joining fails', async () => {
    renderCard(vi.fn(async () => Promise.reject(new Error('The invitation has expired.'))));
    fireEvent.change(field(), { target: { value: 'abc123' } });
    fireEvent.click(join());
    expect(
      await screen.findByText("Couldn't join with that invite: The invitation has expired.")
    ).toBeInTheDocument();
  });
});
