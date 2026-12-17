import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Dialog, DialogContent } from '../primitives/dialog';
import { type ZulipAgentBotsHost, ZulipAgentBotsDialog } from './zulip-agent-bots-dialog';

/** Not a real key. */
const OWNER_KEY = 'NotARealOwnerKey0123456789abcdef';

/** What a person downloads under Account & privacy. */
const OWNER_ZULIPRC = `[api]
email=grace@zulip.example.com
key=${OWNER_KEY}
site=https://zulip.example.com
`;

const REFUSAL =
  "Grace Hopper doesn't own the Switch bot and isn't an organization admin. Use the zuliprc of the person who owns the Switch bot, or of an organization admin.";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function hostWith(overrides: Partial<ZulipAgentBotsHost> = {}): ZulipAgentBotsHost {
  return {
    setOwner: vi.fn().mockResolvedValue({ kind: 'saved' }),
    openExternal: vi.fn().mockResolvedValue(true),
    describeError: (error, fallback) => (error instanceof Error ? error.message : fallback),
    setCloseGuard: vi.fn(),
    ConfirmButton: ({ children, ...props }: { children: ReactNode }) => (
      <button {...props}>{children}</button>
    ),
    ...overrides,
  };
}

const CURRENT_OWNER = 'ada@zulip.example.com';

function show(
  host: ZulipAgentBotsHost,
  {
    orgUrl = 'https://zulip.example.com',
    owner = CURRENT_OWNER,
  }: { orgUrl?: string | null; owner?: string | null } = {}
) {
  const onSaved = vi.fn();
  const onClose = vi.fn();
  render(
    <Dialog open>
      <DialogContent>
        <ZulipAgentBotsDialog
          host={host}
          displayName="Example Zulip"
          orgUrl={orgUrl}
          owner={owner}
          onSaved={onSaved}
          onClose={onClose}
        />
      </DialogContent>
    </Dialog>
  );
  return { onSaved, onClose };
}

function paste(text: string) {
  fireEvent.change(screen.getByLabelText("The account's zuliprc"), { target: { value: text } });
}

const saveButton = () => screen.getByRole('button', { name: 'Save' });

describe('ZulipAgentBotsDialog', () => {
  it('says what agent bots are and whose zuliprc to give', () => {
    show(hostWith());

    expect(screen.getByText(/Each agent posts in Zulip as a bot of its own/)).toBeTruthy();
    expect(screen.getByText(/owned by that person/)).toBeTruthy();
    expect(
      screen.getByText(/Switch moves the bots it already made over to them\. If not, a Zulip admin/)
    ).toBeTruthy();
    expect(
      screen.getByText(
        /Use the zuliprc of the person who owns the Switch bot, or of an organization admin\./
      )
    ).toBeTruthy();
    expect(saveButton()).toHaveProperty('disabled', true);
  });

  it('says whose account makes the bots now, and that one given takes its place', () => {
    show(hostWith());

    expect(screen.getByText(CURRENT_OWNER).tagName).toBe('B');
    expect(screen.getByText(/An account given here takes its place\./)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Turn off agent bots…' })).toBeTruthy();
  });

  it('says agent bots are off, and offers no turning them off again', () => {
    show(hostWith(), { owner: null });

    expect(
      screen.getByText(/Agent bots are off: agents post through the Switch bot.*turn them on\./)
    ).toBeTruthy();
    expect(screen.queryByText(/takes its place/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Turn off agent bots…' })).toBeNull();
  });

  it("links to the account's API key in the connection's organization", () => {
    const host = hostWith();
    show(host);

    fireEvent.click(screen.getByRole('button', { name: /Open Account & privacy in Zulip/ }));

    expect(host.openExternal).toHaveBeenCalledWith(
      'https://zulip.example.com/#settings/account-and-privacy',
      expect.any(String)
    );
  });

  it('reads a pasted zuliprc without keeping or showing it, and saves its account', async () => {
    const host = hostWith();
    const { onSaved } = show(host);

    paste(OWNER_ZULIPRC);

    expect(screen.getByText(/Read the email and key of/)).toBeTruthy();
    expect(screen.getByLabelText("The account's zuliprc")).toHaveProperty('value', '');
    expect(document.body.textContent).not.toContain(OWNER_KEY);
    await act(async () => fireEvent.click(saveButton()));

    expect(host.setOwner).toHaveBeenCalledWith({
      email: 'grace@zulip.example.com',
      apiKey: OWNER_KEY,
    });
    expect(onSaved).toHaveBeenCalledWith(
      "Switch makes the agents' bots on Example Zulip with grace@zulip.example.com now."
    );
    expect(host.setCloseGuard).toHaveBeenNthCalledWith(1, true);
    expect(host.setCloseGuard).toHaveBeenLastCalledWith(false);
  });

  it('reads a dropped zuliprc file', async () => {
    const host = hostWith();
    show(host);

    await act(async () => {
      fireEvent.drop(screen.getByLabelText("The account's zuliprc"), {
        dataTransfer: { files: [new File([OWNER_ZULIPRC], 'zuliprc')], getData: () => '' },
      });
    });

    await waitFor(() => expect(saveButton()).toHaveProperty('disabled', false));
  });

  it("refuses another organization's zuliprc without sending it", async () => {
    const host = hostWith();
    show(host);

    paste(
      OWNER_ZULIPRC.replace('site=https://zulip.example.com', 'site=https://other.example.com')
    );

    expect(
      screen.getByText(
        'This zuliprc is for https://other.example.com, but this connection is to https://zulip.example.com. Use the zuliprc of an account there.'
      )
    ).toBeTruthy();
    expect(saveButton()).toHaveProperty('disabled', true);
    await act(async () => fireEvent.click(saveButton()));
    expect(host.setOwner).not.toHaveBeenCalled();
  });

  it("says what is wrong with a text that isn't a zuliprc, in a person's words", () => {
    show(hostWith());

    paste('[api]\nemail=grace@zulip.example.com\n');

    expect(screen.getByText('This zuliprc has no key for the account.')).toBeTruthy();
    expect(saveButton()).toHaveProperty('disabled', true);
  });

  it("shows the server's refusal as it is, and drops the key rather than keep it for a retry", async () => {
    const host = hostWith({
      setOwner: vi.fn().mockResolvedValue({ kind: 'refused', message: REFUSAL }),
    });
    const { onSaved } = show(host);

    paste(OWNER_ZULIPRC);
    await act(async () => fireEvent.click(saveButton()));

    expect(screen.getByRole('alert').textContent).toBe(REFUSAL);
    expect(onSaved).not.toHaveBeenCalled();
    expect(saveButton()).toHaveProperty('disabled', true);
    expect(screen.queryByText(/Read the email and key of/)).toBeNull();
    expect(document.body.textContent).not.toContain(OWNER_KEY);
  });

  it('says why a save failed when the server never answered, and keeps the account for another try', async () => {
    const setOwner = vi
      .fn()
      .mockRejectedValueOnce(new Error('Switch did not answer in time.'))
      .mockResolvedValueOnce({ kind: 'saved' });
    const host = hostWith({ setOwner });
    const { onSaved } = show(host);

    paste(OWNER_ZULIPRC);
    await act(async () => fireEvent.click(saveButton()));

    expect(screen.getByRole('alert').textContent).toBe('Switch did not answer in time.');
    expect(host.setCloseGuard).toHaveBeenLastCalledWith(false);
    expect(screen.getByText(/Read the email and key of/)).toBeTruthy();
    expect(document.body.textContent).not.toContain(OWNER_KEY);

    await act(async () => fireEvent.click(saveButton()));

    expect(setOwner).toHaveBeenLastCalledWith({
      email: 'grace@zulip.example.com',
      apiKey: OWNER_KEY,
    });
    expect(onSaved).toHaveBeenCalled();
  });

  it('turns agent bots off only after saying what that does', async () => {
    const host = hostWith();
    const { onSaved } = show(host);

    fireEvent.click(screen.getByRole('button', { name: 'Turn off agent bots…' }));

    expect(host.setOwner).not.toHaveBeenCalled();
    expect(
      screen.getByText(
        /Agents go back to posting through the Switch bot, with their name in bold.*The bots Switch already made stay in Zulip until someone deactivates them\./
      )
    ).toBeTruthy();
    await act(async () =>
      fireEvent.click(screen.getByRole('button', { name: 'Turn off agent bots' }))
    );

    expect(host.setOwner).toHaveBeenCalledWith(null);
    expect(onSaved).toHaveBeenCalledWith(
      'Agent bots are off on Example Zulip. Agents post through the Switch bot now.'
    );
  });

  it('goes back from turning off without changing anything', () => {
    const host = hostWith();
    show(host);

    fireEvent.click(screen.getByRole('button', { name: 'Turn off agent bots…' }));
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));

    expect(screen.getByLabelText("The account's zuliprc")).toBeTruthy();
    expect(host.setOwner).not.toHaveBeenCalled();
  });

  it("shows the server's refusal to turn them off", async () => {
    const host = hostWith({
      setOwner: vi
        .fn()
        .mockResolvedValue({ kind: 'refused', message: 'Example Zulip is restarting. Try again.' }),
    });
    const { onSaved } = show(host);

    fireEvent.click(screen.getByRole('button', { name: 'Turn off agent bots…' }));
    await act(async () =>
      fireEvent.click(screen.getByRole('button', { name: 'Turn off agent bots' }))
    );

    expect(screen.getByRole('alert').textContent).toBe('Example Zulip is restarting. Try again.');
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("takes no account while the connection isn't running, since its organization is unknown", () => {
    const host = hostWith();
    show(host, { orgUrl: null });

    expect(
      screen.getByText(/can't tell which Zulip organization Example Zulip is in/)
    ).toBeTruthy();
    expect(screen.queryByLabelText("The account's zuliprc")).toBeNull();
    expect(saveButton()).toHaveProperty('disabled', true);
    expect(screen.getByRole('button', { name: 'Turn off agent bots…' })).toHaveProperty(
      'disabled',
      false
    );
  });
});
