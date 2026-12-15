import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
} from '../contracts/agent-secrets';
import { UNTOLD } from './agent-secrets-tab';
import { SecretRequestCard, type SecretRequestState } from './secret-request-card';

afterEach(cleanup);

const NOTICE = 'Helper asked its owner for a secret. Only Ada can answer, in Switch Console.';
const VALUE = 'placeholder-not-a-real-key';
const REQUEST: AgentSecretRequest = {
  request_id: 'request-1',
  agent_id: 'agent-1',
  agent_name: 'Helper',
  name: 'EXAMPLE_TEST_KEY',
  purpose: 'to call the example API',
  requested_at: '2026-12-01T00:00:00+00:00',
  expires_at: '2099-12-08T00:00:00+00:00',
};

function renderCard(
  state: SecretRequestState,
  extra: { outcome?: 'granted' | 'declined' | null; expiresAt?: string | null } = {}
) {
  render(
    <SecretRequestCard
      notice={<p>{NOTICE}</p>}
      outcome={extra.outcome ?? null}
      expiresAt={extra.expiresAt ?? null}
      state={state}
    />
  );
}

function waiting(
  extra: {
    give?: (input: GiveAgentSecretInput) => Promise<SecretAnswerResult>;
    decline?: (requestId: string) => Promise<SecretAnswerResult>;
    ready?: boolean;
  } = {}
) {
  const give = vi.fn(extra.give ?? (async () => ({ agentTold: true })));
  const decline = vi.fn(extra.decline ?? (async () => ({ agentTold: true })));
  const state: SecretRequestState = {
    kind: 'waiting',
    request: REQUEST,
    sealing: { ready: extra.ready ?? true, note: <p>build-box cannot open secrets yet.</p> },
    give,
    decline,
  };
  return { state, give, decline };
}

const value = () => screen.getByLabelText('Value');
const giveButton = () => screen.getByRole('button', { name: 'Give' });

describe("a secret request's card in a chat", () => {
  it('gives the owner the request with a masked value, and gives it once', async () => {
    const { state, give } = waiting();
    renderCard(state);
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByText('EXAMPLE_TEST_KEY')).toBeInTheDocument();
    expect(screen.getByText('to call the example API')).toBeInTheDocument();
    expect(value()).toHaveClass('[-webkit-text-security:disc]');
    expect(giveButton()).toBeDisabled();

    await userEvent.type(value(), VALUE);
    expect(
      screen.getByText('The agent gets it as the variable EXAMPLE_TEST_KEY.')
    ).toBeInTheDocument();
    await userEvent.click(giveButton());

    expect(give).toHaveBeenCalledTimes(1);
    expect(give).toHaveBeenCalledWith({
      name: 'EXAMPLE_TEST_KEY',
      value: VALUE,
      note: 'to call the example API',
      expiresAt: null,
      delivery: 'env',
    });
    expect(await screen.findByText('Given')).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
    expect(screen.queryByText(VALUE)).toBeNull();
    expect(screen.queryByText(UNTOLD)).toBeNull();
  });

  it('delivers a value of several lines as a file', async () => {
    const { state, give } = waiting();
    renderCard(state);
    await userEvent.type(value(), 'line one{Shift>}{Enter}{/Shift}line two');
    expect(screen.getByText(/as a file named EXAMPLE_TEST_KEY/)).toBeInTheDocument();
    await userEvent.click(giveButton());
    expect(give.mock.calls[0]![0]).toMatchObject({ delivery: 'file' });
  });

  it('clears the value when giving fails, and stays open to try again', async () => {
    const { state } = waiting({
      give: async () => {
        throw new Error('The key changed.');
      },
    });
    renderCard(state);
    await userEvent.type(value(), VALUE);
    await userEvent.click(giveButton());
    expect(await screen.findByRole('alert')).toHaveTextContent('The key changed.');
    expect(value()).toHaveValue('');
  });

  it('declines, and warns when the agent could not be told', async () => {
    const { state, decline } = waiting({ decline: async () => ({ agentTold: false }) });
    renderCard(state);
    await userEvent.click(screen.getByRole('button', { name: 'Decline' }));
    expect(decline).toHaveBeenCalledWith('request-1');
    expect(await screen.findByText('Declined')).toBeInTheDocument();
    expect(screen.getByText(UNTOLD)).toBeInTheDocument();
  });

  it.each([
    [{ outcome: 'granted' as const }, 'Given'],
    [{ outcome: 'declined' as const }, 'Declined'],
    [{ expiresAt: '2020-01-01T00:00:00+00:00' }, 'Expired'],
    [{ expiresAt: '2099-01-01T00:00:00+00:00' }, 'Answered'],
  ])('says how an answered request ended, %o', (extra, label) => {
    renderCard({ kind: 'settled' }, extra);
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
  });

  it("says the outcome Switch's answer names over the open form", () => {
    renderCard(waiting().state, { outcome: 'granted' });
    expect(screen.getByText('Given')).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
  });

  it('shows anyone else only the notice', () => {
    renderCard({ kind: 'notice' }, { outcome: 'granted' });
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(screen.queryByText('Given')).toBeNull();
    expect(screen.queryByText('EXAMPLE_TEST_KEY')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('tells an owner whose Console cannot seal for the machine why, with no form', async () => {
    renderCard(waiting({ ready: false }).state);
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByText('build-box cannot open secrets yet.')).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
    await waitFor(() => expect(screen.queryByRole('button')).toBeNull());
  });
});
