import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
} from '../contracts/agent-secrets';
import { UNTOLD } from './agent-secrets-tab';
import {
  type SecretRequestAnswer,
  SecretRequestCard,
  type SecretRequestState,
} from './secret-request-card';

afterEach(cleanup);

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

const OWNER = { name: 'helper', ownerName: 'Ada', ownedByViewer: true };
const OTHER = { ...OWNER, ownedByViewer: false };
const GIVEN: SecretRequestAnswer = { state: 'granted', at: '2026-12-01T00:05:00+00:00' };

function renderCard(
  state: SecretRequestState,
  extra: {
    answer?: SecretRequestAnswer | null;
    expiresAt?: string | null;
    asker?: typeof OWNER;
  } = {}
) {
  render(
    <SecretRequestCard
      asker={extra.asker ?? OWNER}
      answer={extra.answer ?? null}
      expiresAt={extra.expiresAt ?? null}
      state={state}
    />
  );
}

const header = () => screen.getByText(/asked for a secret/);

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
    expect(header()).toHaveTextContent('helper asked for a secret · your agent');
    expect(screen.queryByText(/can answer/)).toBeNull();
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
    expect(await screen.findByText(/Given by Ada/)).toBeInTheDocument();
    expect(screen.getByText('EXAMPLE_TEST_KEY')).toBeInTheDocument();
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
    expect(await screen.findByText(/Declined by Ada/)).toBeInTheDocument();
    expect(screen.getByText(UNTOLD)).toBeInTheDocument();
  });

  it.each([
    [{ answer: GIVEN }, /^Given by Ada/],
    [{ answer: { ...GIVEN, state: 'declined' as const } }, /^Declined by Ada/],
    [{ expiresAt: '2020-01-01T00:00:00+00:00' }, /^Expired$/],
    [{ expiresAt: '2099-01-01T00:00:00+00:00' }, /^Answered$/],
  ])('says how an answered request ended, %o', (extra, label) => {
    renderCard({ kind: 'settled', asked: null }, extra);
    expect(header()).toBeInTheDocument();
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
  });

  it('keeps the name and purpose on an answered card, with how it ended under them', () => {
    renderCard({ kind: 'settled', asked: REQUEST }, { answer: GIVEN });
    const name = screen.getByText('EXAMPLE_TEST_KEY');
    expect(name.tagName).toBe('CODE');
    expect(screen.getByText('to call the example API')).toBeInTheDocument();
    const status = screen.getByText(/Given by Ada/);
    expect(name.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("says the outcome Switch's answer names over the open form", () => {
    renderCard(waiting().state, { answer: GIVEN });
    expect(screen.getByText(/Given by Ada/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
  });

  it('shows anyone else who asked and how it stands, never the name or purpose', () => {
    renderCard({ kind: 'notice' }, { asker: OTHER });
    expect(header()).toHaveTextContent('helper asked for a secret · owned by Ada');
    expect(screen.getByText('Waiting for Ada')).toBeInTheDocument();
    expect(screen.queryByText('EXAMPLE_TEST_KEY')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    cleanup();
    renderCard({ kind: 'notice' }, { asker: OTHER, answer: GIVEN });
    expect(screen.getByText(/Given by Ada/)).toBeInTheDocument();
  });

  it('tells an owner whose Console cannot seal for the machine why, with no form', async () => {
    renderCard(waiting({ ready: false }).state);
    expect(header()).toBeInTheDocument();
    expect(screen.getByText('build-box cannot open secrets yet.')).toBeInTheDocument();
    expect(screen.queryByLabelText('Value')).toBeNull();
    await waitFor(() => expect(screen.queryByRole('button')).toBeNull());
  });
});
