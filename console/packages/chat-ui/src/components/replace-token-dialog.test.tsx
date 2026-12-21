import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { BridgeConfigField } from '../contracts/switch-servers';
import { Dialog, DialogContent } from '../primitives/dialog';
import { type ReplaceTokenHost, ReplaceTokenDialog } from './replace-token-dialog';

/** Not real tokens. */
const BOT_TOKEN = 'xoxb-not-a-real-token';
const APP_TOKEN = 'xapp-not-a-real-token';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function field(key: string, label: string): BridgeConfigField {
  return {
    key,
    label,
    description: null,
    required: true,
    secret: true,
    kind: 'string',
    default: null,
  };
}

const SLACK_FIELDS = [field('bot_token', 'Bot token'), field('app_token', 'App token')];

function hostWith(overrides: Partial<ReplaceTokenHost> = {}): ReplaceTokenHost {
  return {
    replace: vi.fn().mockResolvedValue({ kind: 'replaced' }),
    checkSlackTokens: vi.fn().mockResolvedValue(undefined),
    describeError: (error, fallback) => (error instanceof Error ? error.message : fallback),
    setCloseGuard: vi.fn(),
    ConfirmButton: ({ children, ...props }: { children: ReactNode }) => (
      <button {...props}>{children}</button>
    ),
    ...overrides,
  };
}

function show(host: ReplaceTokenHost) {
  const onReplaced = vi.fn();
  render(
    <Dialog open>
      <DialogContent>
        <ReplaceTokenDialog
          host={host}
          displayName="Acme Slack"
          platform="slack"
          platformLabel="Slack"
          fields={SLACK_FIELDS}
          onReplaced={onReplaced}
          onClose={vi.fn()}
        />
      </DialogContent>
    </Dialog>
  );
  return { onReplaced };
}

function fill() {
  fireEvent.change(screen.getByLabelText('Bot token'), { target: { value: ` ${BOT_TOKEN} ` } });
  fireEvent.change(screen.getByLabelText('App token'), { target: { value: APP_TOKEN } });
}

const replaceButton = () => screen.getByRole('button', { name: 'Replace tokens' });

describe('ReplaceTokenDialog', () => {
  it('asks for every token before it can be replaced', () => {
    show(hostWith());

    expect(replaceButton()).toHaveProperty('disabled', true);
    fireEvent.change(screen.getByLabelText('Bot token'), { target: { value: BOT_TOKEN } });
    expect(replaceButton()).toHaveProperty('disabled', true);
  });

  it("checks Slack's two tokens with Slack, then saves them trimmed and says so", async () => {
    const host = hostWith();
    const { onReplaced } = show(host);

    fill();
    await act(async () => fireEvent.click(replaceButton()));

    expect(host.checkSlackTokens).toHaveBeenCalledWith(BOT_TOKEN, APP_TOKEN);
    expect(host.replace).toHaveBeenCalledWith({ bot_token: BOT_TOKEN, app_token: APP_TOKEN });
    expect(onReplaced).toHaveBeenCalledWith(
      'Replaced the Slack tokens. Acme Slack restarted with the new tokens.'
    );
    expect(host.setCloseGuard).toHaveBeenNthCalledWith(1, true);
    expect(host.setCloseGuard).toHaveBeenLastCalledWith(false);
  });

  it('saves nothing when Slack refuses a token, and says which', async () => {
    const host = hostWith({
      checkSlackTokens: vi.fn().mockRejectedValue(new Error('Slack refused the app-level token.')),
    });
    const { onReplaced } = show(host);

    fill();
    await act(async () => fireEvent.click(replaceButton()));

    expect(screen.getByRole('alert').textContent).toBe('Slack refused the app-level token.');
    expect(host.replace).not.toHaveBeenCalled();
    expect(onReplaced).not.toHaveBeenCalled();
  });

  it("shows the server's refusal as it is, keeping what was typed", async () => {
    const host = hostWith({
      replace: vi
        .fn()
        .mockResolvedValue({ kind: 'refused', message: 'Slack says the bot token is revoked.' }),
    });
    show(host);

    fill();
    await act(async () => fireEvent.click(replaceButton()));

    expect(screen.getByRole('alert').textContent).toBe('Slack says the bot token is revoked.');
    expect(replaceButton()).toHaveProperty('disabled', false);
  });
});
