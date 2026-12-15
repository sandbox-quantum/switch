// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  type CloudUpdateOutcome,
  type CloudUpdateRequest,
  type CloudVersion,
  DONE_SHOWN_MS,
} from '../model/cloud-update';
import { CloudUpdateSection } from './cloud-update';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function version(extra: Partial<CloudVersion> = {}): CloudVersion {
  return {
    current: '0.3.0',
    target: '0.4.0',
    update_available: true,
    can_update: true,
    busy_agents: 0,
    update: null,
    ...extra,
  };
}

function updating(
  state: NonNullable<CloudVersion['update']>['state'],
  extra: Partial<CloudVersion> = {}
): CloudVersion {
  return version({
    update: {
      mode: 'when_idle',
      state,
      started_at: '2026-12-15T10:00:00Z',
      wait_until: null,
      error: null,
    },
    ...extra,
  });
}

function show(
  shown: CloudVersion,
  {
    sleeping = false,
    outcome = { kind: 'started', version: updating('waiting'), downgraded: false },
  }: { sleeping?: boolean; outcome?: CloudUpdateOutcome | Error } = {}
) {
  const start = vi.fn(async (_request: CloudUpdateRequest): Promise<CloudUpdateOutcome> => {
    if (outcome instanceof Error) throw outcome;
    return outcome;
  });
  const onChanged = vi.fn();
  const view = render(
    <CloudUpdateSection
      version={shown}
      sleeping={sleeping}
      layout="card"
      start={start}
      onChanged={onChanged}
    />
  );
  return { start, onChanged, view };
}

const button = (name: string) => screen.getByRole('button', { name });

describe('CloudUpdateSection', () => {
  it('shows the version and that it is up to date, with nothing to press', () => {
    show(version({ current: '0.4.0', update_available: false }));
    expect(screen.getByTestId('cloud-update')).toHaveTextContent('Version 0.4.0 · Up to date');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('offers an update, saying it comes on its own within 2 days', () => {
    show(version());
    expect(screen.getByText('Version 0.3.0 · 0.4.0 is available')).toBeInTheDocument();
    expect(screen.getByText('It updates on its own within 2 days.')).toBeInTheDocument();
    expect(button('Update')).toBeEnabled();
  });

  it('shows only the version line to someone who may not update it', () => {
    show(version({ can_update: false }));
    expect(screen.getByText('Version 0.3.0')).toBeInTheDocument();
    expect(screen.queryByText(/is available/)).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('calls a version it has no name for an older one', () => {
    show(version({ current: null }));
    expect(screen.getByText('Version an older version · 0.4.0 is available')).toBeInTheDocument();
  });

  it('with no agent busy, asks once and updates now', async () => {
    const { start, onChanged } = show(version());
    fireEvent.click(button('Update'));
    expect(await screen.findByText('Update your cloud device?')).toBeInTheDocument();
    expect(
      screen.getByText(/restarts on 0\.4\.0\. This takes about a minute\./)
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Update when agents finish' })).toBeNull();
    fireEvent.click(button('Update now'));
    await waitFor(() => expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: false }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('with agents busy, offers to wait for them or to stop them now', async () => {
    const { start } = show(version({ busy_agents: 2 }));
    fireEvent.click(button('Update'));
    expect(await screen.findByText(/2 agents are working right now\./)).toBeInTheDocument();
    expect(
      screen.getByText(
        /Update now stops replies that are running\. Your cloud device restarts in about a minute, and the chat notes any reply that was stopped\./
      )
    ).toBeInTheDocument();
    fireEvent.click(button('Update when agents finish'));
    await waitFor(() => expect(start).toHaveBeenCalledWith({ mode: 'when_idle', seen_busy: true }));
  });

  it('with agents busy, Update now stops them, having said so', async () => {
    const { start } = show(version({ busy_agents: 1 }));
    fireEvent.click(button('Update'));
    expect(await screen.findByText(/1 agent is working right now\./)).toBeInTheDocument();
    fireEvent.click(button('Update now'));
    await waitFor(() => expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: true }));
  });

  it('says so when an agent began replying and Switch chose to wait for it', async () => {
    const { start } = show(version(), {
      outcome: { kind: 'started', version: updating('waiting'), downgraded: true },
    });
    fireEvent.click(button('Update'));
    fireEvent.click(await screen.findByRole('button', { name: 'Update now' }));
    expect(
      await screen.findByText("An agent started replying, so it will update when it's done.")
    ).toBeInTheDocument();
    fireEvent.click(button('Update now instead'));
    await waitFor(() => expect(start).toHaveBeenLastCalledWith({ mode: 'now', seen_busy: true }));
  });

  it('while waiting for agents, offers to update now instead', async () => {
    const { start } = show(updating('waiting'));
    expect(screen.getByText('Waiting for agents to finish…')).toBeInTheDocument();
    fireEvent.click(button('Update now instead'));
    await waitFor(() => expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: true }));
  });

  it('when agents are still busy, offers to update now or keep waiting', async () => {
    const { start } = show(updating('still_busy'), {
      outcome: { kind: 'started', version: updating('still_busy'), downgraded: false },
    });
    expect(screen.getByText('Agents are still busy')).toBeInTheDocument();
    expect(button('Update now')).toBeEnabled();
    fireEvent.click(button('Keep waiting'));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({
        mode: 'when_idle',
        seen_busy: true,
        keep_waiting: true,
      })
    );
    fireEvent.click(button('Update now'));
    await waitFor(() => expect(start).toHaveBeenLastCalledWith({ mode: 'now', seen_busy: true }));
  });

  it('lists the steps while it restarts and starts', () => {
    const { view } = show(updating('restarting'));
    const status = screen.getByRole('status');
    expect(status).toHaveTextContent('Updating to 0.4.0… · About a minute');
    expect(status).toHaveTextContent('Waiting for agents to finish');
    expect(status).toHaveTextContent('Restarting');
    expect(status).toHaveTextContent('Starting on 0.4.0');
    expect(screen.getAllByLabelText('Done')).toHaveLength(1);
    expect(screen.getByLabelText('In progress').closest('li')).toHaveTextContent('Restarting');
    view.rerender(
      <CloudUpdateSection
        version={updating('starting')}
        sleeping={false}
        layout="card"
        start={vi.fn()}
        onChanged={vi.fn()}
      />
    );
    expect(screen.getAllByLabelText('Done')).toHaveLength(2);
    expect(screen.getByLabelText('In progress').closest('li')).toHaveTextContent(
      'Starting on 0.4.0'
    );
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('says it is up to date once done, then shows the usual view', () => {
    vi.useFakeTimers();
    show(updating('done', { current: '0.4.0', update_available: false }));
    expect(screen.getByText('Up to date · 0.4.0')).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(DONE_SHOWN_MS));
    expect(screen.queryByText('Up to date · 0.4.0')).toBeNull();
    expect(screen.getByTestId('cloud-update')).toHaveTextContent('Version 0.4.0 · Up to date');
  });

  it('says a failed update left it as it was, and offers to try again', async () => {
    show(updating('failed'));
    expect(screen.getByText("The update didn't finish.")).toBeInTheDocument();
    expect(
      screen.getByText('Your cloud device is back on 0.3.0 and your agents are running.')
    ).toBeInTheDocument();
    fireEvent.click(button('Try again'));
    expect(await screen.findByText('Update your cloud device?')).toBeInTheDocument();
  });

  it('tells an asleep device it wakes on the new version', async () => {
    const { start } = show(version(), { sleeping: true });
    expect(
      screen.getByText('Asleep. Update it now and it wakes on 0.4.0 next time.')
    ).toBeInTheDocument();
    fireEvent.click(button('Update'));
    expect(
      await screen.findByText('Your cloud device is asleep. It wakes on 0.4.0 next time.')
    ).toBeInTheDocument();
    fireEvent.click(button('Update now'));
    await waitFor(() => expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: false }));
  });

  it('says an asleep device is ready to wake on the new version once asked', () => {
    show(updating('waiting'), { sleeping: true });
    expect(screen.getByText('Ready: it wakes on 0.4.0 next time.')).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it.each([
    ['not_owner', 'Only the person who owns this cloud device can update it.'],
    ['not_available', "There's no update to install right now."],
    ['in_progress', 'An update is already in progress.'],
    [
      'limit',
      "You've updated this cloud device a few times today. Try again tomorrow, or wait for it to update on its own.",
    ],
    ['busy', 'Lots of updates are running. Try again in a few minutes.'],
  ] as const)('says a %s refusal in a sentence', async (refusal, text) => {
    show(version(), { outcome: { kind: 'refused', refusal } });
    fireEvent.click(button('Update'));
    fireEvent.click(await screen.findByRole('button', { name: 'Update now' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(text);
  });

  it('never shows the error itself when Switch cannot be reached', async () => {
    show(version(), { outcome: new Error('fetch failed: ECONNRESET') });
    fireEvent.click(button('Update'));
    fireEvent.click(await screen.findByRole('button', { name: 'Update now' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(
      "Couldn't reach Switch to start the update. Try again in a moment."
    );
    expect(alert).not.toHaveTextContent('ECONNRESET');
  });

  it('keeps a click inside it from reaching the card around it', () => {
    const opened = vi.fn();
    render(
      <div onClick={opened}>
        <CloudUpdateSection
          version={version()}
          sleeping={false}
          layout="card"
          start={vi.fn()}
          onChanged={vi.fn()}
        />
      </div>
    );
    fireEvent.click(button('Update'));
    expect(opened).not.toHaveBeenCalled();
  });
});
