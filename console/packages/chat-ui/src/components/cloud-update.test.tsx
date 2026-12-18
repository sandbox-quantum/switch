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
    up_to_date: false,
    on_hold: false,
    update_available: true,
    can_update: true,
    busy_agents: 0,
    update: null,
    ...extra,
  };
}

function updating(
  state: NonNullable<CloudVersion['update']>['state'],
  extra: Partial<CloudVersion> = {},
  update: Partial<NonNullable<CloudVersion['update']>> = {}
): CloudVersion {
  return version({
    update: {
      mode: 'when_idle',
      state,
      started_at: '2026-12-15T10:00:00Z',
      wait_until: null,
      error: null,
      downgraded: false,
      was_asleep: false,
      ...update,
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
  const notify = vi.fn();
  const view = render(
    <CloudUpdateSection
      version={shown}
      sleeping={sleeping}
      layout="card"
      start={start}
      onChanged={onChanged}
      notify={notify}
    />
  );
  const rerender = (next: CloudVersion) =>
    view.rerender(
      <CloudUpdateSection
        version={next}
        sleeping={sleeping}
        layout="card"
        start={start}
        onChanged={onChanged}
        notify={notify}
      />
    );
  return { start, onChanged, notify, view, rerender };
}

const button = (name: string) => screen.getByRole('button', { name });
const section = () => screen.getByTestId('cloud-update');

describe('the version line', () => {
  it('says up to date, with nothing to press', () => {
    show(version({ current: '0.4.0', target: null, up_to_date: true, update_available: false }));
    expect(section()).toHaveTextContent('Version: 0.4.0 · Up to date');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('offers Update now to the owner once a newer version is out', () => {
    show(version());
    expect(section()).toHaveTextContent('Version: 0.3.0 · Update available (0.4.0)');
    expect(button('Update now')).toBeEnabled();
  });

  it('shows what is available, without a button, to someone who may not update it', () => {
    show(version({ can_update: false }));
    expect(section()).toHaveTextContent('Version: 0.3.0 · Update available (0.4.0)');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('shows what is available, without a button, before the update is offered', () => {
    show(version({ update_available: false, can_update: false }));
    expect(section()).toHaveTextContent('Version: 0.3.0 · Update available (0.4.0)');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('says an update is on hold while the rollout is paused or stopped', () => {
    show(version({ on_hold: true, update_available: false, can_update: false }));
    expect(section()).toHaveTextContent('Version: 0.3.0 · An update is on hold');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('names the newer version where Switch has a name for it', () => {
    show(version({ current: null }));
    expect(section()).toHaveTextContent(/^Version: Update available \(0\.4\.0\)Update now$/);
    expect(button('Update now')).toBeEnabled();
  });
});

describe('a version Switch has no name for', () => {
  const lineText = () => section().textContent;

  it('says Latest on the newest version, and nothing more', () => {
    show(version({ current: null, target: null, up_to_date: true, update_available: false }));
    expect(lineText()).toBe('Version: Latest');
    expect(section()).not.toHaveTextContent('Up to date');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('says Update available, once, with Update now, when a newer version is out', () => {
    show(version({ current: null, target: null }));
    expect(lineText()).toBe('Version: Update availableUpdate now');
    expect(button('Update now')).toBeEnabled();
  });

  it('asks to update without naming a target it has no name for', async () => {
    show(version({ current: null, target: null }));
    fireEvent.click(button('Update now'));
    expect(await screen.findByText('Update your cloud device?')).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent('older version');
    expect(document.body).not.toHaveTextContent('Update to');
  });

  it('names the version it runs, with the newer one unnamed', () => {
    show(version({ current: '0.3.0', target: null }));
    expect(section()).toHaveTextContent('Version: 0.3.0 · Update available');
    expect(section()).not.toHaveTextContent('(');
  });

  it('says Unknown where the list says neither', () => {
    show(version({ current: null, target: null, up_to_date: false, update_available: false }));
    expect(lineText()).toBe('Version: Unknown');
  });

  it('follows an update without naming either version', () => {
    show(updating('starting', { current: null, target: null }));
    expect(section()).toHaveTextContent('Updating');
    expect(section()).toHaveTextContent('Starting on the new version');
    expect(section()).not.toHaveTextContent('Updating to');
  });

  it('says Latest once done, with a toast that names no version', () => {
    const { rerender, notify } = show(updating('starting', { current: null, target: null }));
    rerender(
      updating('done', { current: null, target: null, up_to_date: true, update_available: false })
    );
    expect(lineText()).toBe('Version: Latest');
    expect(notify).toHaveBeenCalledWith('Your cloud device is updated.');
  });

  it('says a failed update left it on the same version', () => {
    show(updating('failed', { current: null, target: null }, { error: 'update_failed' }));
    expect(section()).toHaveTextContent('Version: Update available');
    expect(section()).toHaveTextContent(
      "The update didn't finish. Nothing changed: your cloud device is still on the same version."
    );
  });

  it('says a version that did not start leaves it on its current one', () => {
    show(
      updating(
        'failed',
        { current: null, held_back: true, update_available: false, can_update: false },
        { error: 'start_failed' }
      )
    );
    expect(lineText()).toBe(
      "This version didn't start on your cloud device, so it's staying on its current version. It will update once a fixed version is out."
    );
  });

  it('tells an asleep device it moves, and wakes on the new version', () => {
    const { rerender } = show(updating('waiting', { current: null, target: null }), {
      sleeping: true,
    });
    expect(section()).toHaveTextContent(/^Updating while it sleeps…$/);
    rerender(
      updating(
        'ready_on_wake',
        { current: null, target: null, update_available: false, can_update: false },
        { was_asleep: true }
      )
    );
    expect(section()).toHaveTextContent(/^Ready: it wakes on the new version next time\.$/);
  });
});

describe('a version that did not start here', () => {
  it('says so in place of Update now, until a new version is out', () => {
    show(
      updating(
        'failed',
        { held_back: true, update_available: false, can_update: false },
        { error: 'start_failed' }
      )
    );
    expect(section()).toHaveTextContent(
      "This version didn't start on your cloud device, so it's staying on 0.3.0. It will update once a fixed version is out."
    );
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('offers Update now again for a newer version', () => {
    show(version({ held_back: false, target: '0.5.0' }));
    expect(button('Update now')).toBeEnabled();
  });
});

describe('the confirm dialogs', () => {
  it('when idle: one Update now, focused, no warning about stopping replies', async () => {
    const { start, onChanged } = show(version());
    fireEvent.click(button('Update now'));
    expect(await screen.findByText('Update your cloud device to 0.4.0?')).toBeInTheDocument();
    expect(
      screen.getByText(
        "It restarts on the new version, which takes a few minutes. Your agents start again by themselves, and messages sent meanwhile are answered once it's back."
      )
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Update when agents finish' })).toBeNull();
    expect(screen.queryByText(/interrupted/)).toBeNull();
    const dialogButtons = screen.getAllByRole('button', { name: 'Update now' });
    const confirm = dialogButtons[dialogButtons.length - 1];
    await waitFor(() => expect(confirm).toHaveFocus());
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: false, target: '0.4.0' })
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('when busy: waiting is the focused choice, and Update now says what it stops', async () => {
    const { start } = show(version({ busy_agents: 2 }));
    fireEvent.click(button('Update now'));
    expect(await screen.findByText('2 agents are replying right now.')).toBeInTheDocument();
    expect(
      screen.getByText('We wait for their replies to finish, then restart. It takes a few minutes.')
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'Their replies stop and your cloud device restarts, which takes a few minutes. Stopped replies are marked as interrupted in chat.'
      )
    ).toBeInTheDocument();
    expect(
      screen.getByText("Messages sent during the restart are answered once it's back.")
    ).toBeInTheDocument();
    const wait = button('Update when agents finish');
    await waitFor(() => expect(wait).toHaveFocus());
    fireEvent.click(wait);
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ mode: 'when_idle', seen_busy: true, target: '0.4.0' })
    );
  });

  it('when busy: Update now is outlined in the warning colour and stops them', async () => {
    const { start } = show(version({ busy_agents: 1 }));
    fireEvent.click(button('Update now'));
    expect(await screen.findByText('1 agent is replying right now.')).toBeInTheDocument();
    expect(
      screen.getByText('We wait for its reply to finish, then restart. It takes a few minutes.')
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'Its reply stops and your cloud device restarts, which takes a few minutes. A stopped reply is marked as interrupted in chat.'
      )
    ).toBeInTheDocument();
    const buttons = screen.getAllByRole('button', { name: 'Update now' });
    const now = buttons[buttons.length - 1];
    expect(now.className).toContain('border-foreground-warning');
    expect(now.className).toContain('text-foreground-warning');
    fireEvent.click(now);
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: true, target: '0.4.0' })
    );
  });

  it('Escape and the close button send nothing either', async () => {
    const { start } = show(version({ busy_agents: 1 }));
    fireEvent.click(button('Update now'));
    await screen.findByText('1 agent is replying right now.');
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(button('Update now'));
    await screen.findByText('1 agent is replying right now.');
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(start).not.toHaveBeenCalled();
  });

  it('Cancel sends nothing', async () => {
    const { start } = show(version({ busy_agents: 1 }));
    fireEvent.click(button('Update now'));
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByText('1 agent is replying right now.')).toBeNull());
    expect(start).not.toHaveBeenCalled();
  });
});

describe('waiting and progress', () => {
  it('says so when an agent began replying and Switch chose to wait for it', async () => {
    const { start } = show(version(), {
      outcome: { kind: 'started', version: updating('waiting'), downgraded: true },
    });
    fireEvent.click(button('Update now'));
    const confirms = await screen.findAllByRole('button', { name: 'Update now' });
    fireEvent.click(confirms[confirms.length - 1]);
    expect(
      await screen.findByText("An agent started replying, so it will update when it's done.")
    ).toBeInTheDocument();
    fireEvent.click(button('Update now instead'));
    await waitFor(() =>
      expect(start).toHaveBeenLastCalledWith({ mode: 'now', seen_busy: true, target: '0.4.0' })
    );
  });

  it('says plainly when it waits on a reply that started after the press', () => {
    show(updating('waiting', { busy_agents: 1 }, { downgraded: true, late_reply: true }));
    expect(section()).toHaveTextContent(
      'A reply started after you pressed Update now, so it will update when that reply is done.'
    );
    expect(button('Update now instead')).toBeEnabled();
  });

  it('says the race after a reload too, from the server', () => {
    show(updating('waiting', {}, { downgraded: true }));
    expect(
      screen.getByText("An agent started replying, so it will update when it's done.")
    ).toBeInTheDocument();
  });

  it('while waiting, shows the steps and offers Update now instead', async () => {
    const { start } = show(updating('waiting', { busy_agents: 2 }));
    const status = screen.getByRole('status');
    expect(status).toHaveTextContent('Updating to 0.4.0');
    expect(screen.getByLabelText('In progress').closest('li')).toHaveTextContent(
      'Waiting for 2 agents to finish replying'
    );
    expect(status).toHaveTextContent('Restarting, a few minutes');
    expect(status).toHaveTextContent('Starting on 0.4.0');
    expect(section()).toHaveTextContent('Update now instead · stops their replies');
    expect(button('Update now instead').className).toContain('text-foreground-warning');
    fireEvent.click(button('Update now instead'));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: true, target: '0.4.0' })
    );
  });

  it('with one agent replying, the link says it stops its reply', () => {
    show(updating('waiting', { busy_agents: 1 }));
    expect(section()).toHaveTextContent('Update now instead · stops its reply');
  });

  it('after 30 minutes, offers to keep waiting or update now', async () => {
    const { start } = show(updating('still_busy', { busy_agents: 1 }), {
      outcome: { kind: 'started', version: updating('still_busy'), downgraded: false },
    });
    expect(section()).toHaveTextContent('Agents are still busy');
    expect(section()).toHaveTextContent('After 30 minutes. Nothing has changed yet.');
    expect(button('Update now').className).toContain('border-foreground-warning');
    fireEvent.click(button('Keep waiting'));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({
        mode: 'when_idle',
        seen_busy: true,
        keep_waiting: true,
        target: '0.4.0',
      })
    );
    fireEvent.click(button('Update now'));
    await waitFor(() =>
      expect(start).toHaveBeenLastCalledWith({ mode: 'now', seen_busy: true, target: '0.4.0' })
    );
  });

  it('names where it goes mid-start, when the device no longer has a target', () => {
    show(updating('starting', { target: null, update_available: false }, { target: '0.4.0' }));
    expect(section()).toHaveTextContent('Starting on 0.4.0');
    expect(section()).not.toHaveTextContent('a newer version');
  });

  it('shows the steps, not "while it sleeps", for a device put to sleep for its restart', () => {
    show(updating('restarting'), { sleeping: true });
    expect(section()).toHaveTextContent('Restarting, a few minutes');
    expect(section()).not.toHaveTextContent('while it sleeps');
  });

  it('marks each step as it restarts and starts', () => {
    const { rerender } = show(updating('restarting'));
    expect(screen.getAllByLabelText('Done')).toHaveLength(1);
    expect(screen.getByLabelText('In progress').closest('li')).toHaveTextContent(
      'Restarting, a few minutes'
    );
    rerender(updating('starting'));
    expect(screen.getAllByLabelText('Done')).toHaveLength(2);
    expect(screen.getByLabelText('In progress').closest('li')).toHaveTextContent(
      'Starting on 0.4.0'
    );
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('once done: up to date, and a toast it followed', () => {
    vi.useFakeTimers();
    const { rerender, notify } = show(updating('starting'));
    rerender(
      updating('done', {
        current: '0.4.0',
        target: null,
        up_to_date: true,
        update_available: false,
      })
    );
    expect(section()).toHaveTextContent('Version: 0.4.0 · Up to date');
    expect(notify).toHaveBeenCalledWith('Your cloud device is on 0.4.0.');
    act(() => vi.advanceTimersByTime(DONE_SHOWN_MS));
    expect(section()).toHaveTextContent('Version: 0.4.0 · Up to date');
  });
});

describe('someone who may not update it', () => {
  it('sees an update under way, with nothing to press', () => {
    show(updating('waiting', { can_update: false, busy_agents: 1 }));
    expect(section()).toHaveTextContent('Waiting for 1 agent to finish replying');
    expect(screen.queryByRole('button')).toBeNull();
    cleanup();
    show(updating('still_busy', { can_update: false }));
    expect(section()).toHaveTextContent('Agents are still busy');
    expect(screen.queryByRole('button')).toBeNull();
  });
});

describe('when it did not update', () => {
  it.each([
    ['update_failed', false, 'Nothing changed: your cloud device is still on 0.3.0.'],
    ['update_failed', true, 'still on 0.3.0 and wakes on it next time.'],
    ['not_available', false, "The update didn't start. Nothing changed on your cloud device."],
    ['stopped', false, 'The update stopped because your cloud device was paused or turned off.'],
  ] as const)('%s (asleep %s) says only what is known', (error, wasAsleep, text) => {
    show(updating('failed', {}, { error, was_asleep: wasAsleep }));
    expect(section()).toHaveTextContent(text);
    expect(section()).not.toHaveTextContent('back on');
  });

  it('back on its old version: says so, and offers Try again', async () => {
    show(updating('failed', {}, { error: 'start_failed' }));
    expect(
      screen.getByText(
        "The update didn't finish. Your cloud device is back on 0.3.0 and your agents are running."
      )
    ).toBeInTheDocument();
    fireEvent.click(button('Try again'));
    expect(await screen.findByText('Update your cloud device to 0.4.0?')).toBeInTheDocument();
  });

  it('never claims a version when it could not be moved back', () => {
    show(updating('failed', {}, { error: 'rollback_failed' }));
    expect(
      screen.getByText("The update didn't finish. We've been alerted and are looking at it.")
    ).toBeInTheDocument();
    expect(section()).not.toHaveTextContent('0.3.0');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('after 2 hours busy: says the agents stayed busy, and offers Try again', () => {
    show(updating('failed', {}, { error: 'stayed_busy' }));
    expect(screen.getByText("Your agents stayed busy, so it didn't update.")).toBeInTheDocument();
    expect(button('Try again')).toBeEnabled();
  });

  it('a newer version still being tested: says so, with nothing to press', () => {
    show(
      updating(
        'failed',
        { target: '0.5.0', update_available: false, can_update: false },
        { error: 'newer_testing' }
      )
    );
    expect(
      screen.getByText("A newer version is being tested. You can update once it's ready.")
    ).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
  });
});

describe('an asleep device', () => {
  it('moves without waking or asking which way', async () => {
    const { start } = show(version(), { sleeping: true });
    fireEvent.click(button('Update now'));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ mode: 'now', seen_busy: false, target: '0.4.0' })
    );
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('while it is being moved, says so, not yet that it is ready', () => {
    show(updating('restarting', {}, { was_asleep: true }), { sleeping: true });
    expect(section()).toHaveTextContent('Updating to 0.4.0 while it sleeps');
    expect(section()).not.toHaveTextContent('Ready');
  });

  it('says it is ready to wake on the new version', () => {
    show(updating('ready_on_wake', {}, { was_asleep: true }), { sleeping: true });
    expect(screen.getByText('Ready: it wakes on 0.4.0 next time.')).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
  });
});

describe('refusals', () => {
  it.each([
    ['not_owner', 'Only the person who owns this cloud device can update it.'],
    ['not_available', "There's no update to install right now."],
    ['in_progress', 'An update is already in progress.'],
    ['daily_limit', "You've updated this cloud device 5 times today. Try again tomorrow."],
    ['busy', 'Lots of updates are running. Try again in a few minutes.'],
  ] as const)('says a %s refusal in a sentence', async (refusal, text) => {
    show(version(), { outcome: { kind: 'refused', refusal } });
    fireEvent.click(button('Update now'));
    const confirms = await screen.findAllByRole('button', { name: 'Update now' });
    fireEvent.click(confirms[confirms.length - 1]);
    expect(await screen.findByRole('alert')).toHaveTextContent(text);
  });

  it('a refusal goes once the update moves on', async () => {
    const { rerender } = show(updating('waiting'), {
      outcome: { kind: 'refused', refusal: 'busy' },
    });
    fireEvent.click(button('Update now instead'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Lots of updates are running');
    rerender(updating('done', { current: '0.4.0', target: null, up_to_date: true }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it('a changed target refreshes quietly', async () => {
    const { onChanged } = show(version(), {
      outcome: { kind: 'refused', refusal: 'target_changed' },
    });
    fireEvent.click(button('Update now'));
    const confirms = await screen.findAllByRole('button', { name: 'Update now' });
    fireEvent.click(confirms[confirms.length - 1]);
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('never shows the error itself when Switch cannot be reached', async () => {
    show(version(), { outcome: new Error('fetch failed: ECONNRESET') });
    fireEvent.click(button('Update now'));
    const confirms = await screen.findAllByRole('button', { name: 'Update now' });
    fireEvent.click(confirms[confirms.length - 1]);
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
          notify={vi.fn()}
        />
      </div>
    );
    fireEvent.click(button('Update now'));
    expect(opened).not.toHaveBeenCalled();
  });
});
