import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { RoomSettingsHost } from '../contracts/room-settings';
import { AgentActivityField } from './room-settings-sections';

function hostWith(updateRoom: RoomSettingsHost['updateRoom']): RoomSettingsHost {
  return {
    updateRoom,
    describe: (cause: unknown, fallback: string) =>
      cause instanceof Error ? cause.message : fallback,
  } as unknown as RoomSettingsHost;
}

describe('AgentActivityField', () => {
  afterEach(cleanup);

  it('lets someone who may change the room show only that its agents work', async () => {
    const updateRoom = vi.fn(async () => ({}) as never);
    render(<AgentActivityField current="all" canWrite host={hostWith(updateRoom)} />);

    await userEvent.click(screen.getByRole('combobox', { name: 'Agent activity' }));
    await userEvent.click(
      await screen.findByRole('option', { name: 'Only that an agent is working' })
    );

    expect(updateRoom).toHaveBeenCalledWith({ agentActivity: 'status' });
    await waitFor(() => expect(screen.getByText('Saved.')).toBeTruthy());
  });

  it('says why a change was refused, in the server’s words', async () => {
    const updateRoom = vi.fn(async () => {
      throw new Error('Only the room’s owner or a room admin can change it.');
    });
    render(<AgentActivityField current="all" canWrite host={hostWith(updateRoom)} />);

    await userEvent.click(screen.getByRole('combobox', { name: 'Agent activity' }));
    await userEvent.click(
      await screen.findByRole('option', { name: 'Only that an agent is working' })
    );

    await waitFor(() =>
      expect(
        screen.getByText('Not saved — Only the room’s owner or a room admin can change it.')
      ).toBeTruthy()
    );
  });

  it('shows the setting as words to someone who may not change it', () => {
    render(<AgentActivityField current="status" canWrite={false} host={hostWith(vi.fn())} />);

    expect(screen.queryByRole('combobox', { name: 'Agent activity' })).toBeNull();
    expect(screen.getByText('Only that an agent is working')).toBeTruthy();
    expect(screen.getByText(/People who don’t manage the room see “Working…”/)).toBeTruthy();
  });
});
