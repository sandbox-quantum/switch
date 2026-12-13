import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  AgentSecret,
  AgentSecretDelivery,
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
  SecretExpiryChange,
} from '../contracts/agent-secrets';
import { AgentSecretsTab, inferDelivery, secretWarnings, UNTOLD } from './agent-secrets-tab';

afterEach(cleanup);

const VALUE = 'example-secret-value';

function read<T>(data: T) {
  return { data, isPending: false, isError: false, error: null };
}

const OWNED: AgentSecret = {
  id: 'secret-1',
  name: 'EXAMPLE_API_KEY',
  note: 'for the example API',
  expires_at: '2026-12-31T00:00:00+00:00',
  created_at: '2026-12-01T00:00:00+00:00',
  updated_at: '2026-12-01T00:00:00+00:00',
  grants: [
    {
      grant_id: 'grant-1',
      agent_id: 'agent-1',
      controller_id: 'controller-1',
      delivery: 'file',
      revision: 1,
      scope: { sessionMaxSeconds: 86400 },
      created_at: '2026-12-01T00:00:00+00:00',
      updated_at: '2026-12-01T00:00:00+00:00',
    },
  ],
};

function renderTab(
  extra: {
    give?: (input: GiveAgentSecretInput) => Promise<SecretAnswerResult>;
    declineRequest?: (requestId: string) => Promise<SecretAnswerResult>;
    revoke?: (secretId: string) => Promise<void>;
    setExpiry?: (secretId: string, expiresAt: string | null) => Promise<SecretExpiryChange>;
    ready?: boolean;
    machineName?: string | null;
    addressingOpen?: boolean;
    cloud?: boolean;
    secrets?: AgentSecret[];
    requests?: AgentSecretRequest[];
    deliveries?: AgentSecretDelivery[];
  } = {}
) {
  const give = vi.fn(extra.give ?? (async () => ({ agentTold: null })));
  const revoke = vi.fn(extra.revoke ?? (async () => {}));
  const setExpiry = vi.fn(extra.setExpiry ?? (async () => ({ revoked_grants: 0, message: null })));
  const deleteSecret = vi.fn(async () => {});
  const declineRequest = vi.fn(extra.declineRequest ?? (async () => ({ agentTold: true })));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AgentSecretsTab
        agentId="agent-1"
        agentName="Helper"
        machineName={extra.machineName === undefined ? 'build-box' : extra.machineName}
        cloud={extra.cloud ?? false}
        addressingOpen={extra.addressingOpen ?? false}
        secrets={read(extra.secrets ?? [])}
        deliveries={read(extra.deliveries ?? [])}
        requests={read(extra.requests ?? [])}
        sealing={{ ready: extra.ready ?? true, note: <p>Sealed to build-box’s key.</p> }}
        checkName={async (name) =>
          name.toUpperCase().startsWith('SWITCH_') ? 'is reserved for Switch' : null
        }
        give={give}
        revoke={revoke}
        setNote={vi.fn(async () => {})}
        setExpiry={setExpiry}
        deleteSecret={deleteSecret}
        declineRequest={declineRequest}
      />
    </QueryClientProvider>
  );
  return { give, revoke, setExpiry, deleteSecret, declineRequest };
}

const submit = () =>
  within(screen.getByRole('dialog')).getByRole('button', { name: 'Give to Helper' });
const openAdd = () => userEvent.click(screen.getByRole('button', { name: 'Add secret' }));
const openMenu = async (name: string) => {
  await userEvent.click(screen.getByRole('button', { name: `${name} actions` }));
  return screen.findByRole('menu');
};

describe("an agent's Secrets section", () => {
  it('lists what is given to the agent, and revokes only after asking', async () => {
    const expired: AgentSecret = {
      ...OWNED,
      id: 'secret-3',
      name: 'OLD_KEY',
      expires_at: '2020-01-01T00:00:00+00:00',
      grants: [
        {
          ...OWNED.grants[0]!,
          grant_id: 'grant-3',
          delivery: 'env',
          scope: { sessionMaxSeconds: 3600 },
        },
      ],
    };
    const later = { ...OWNED, expires_at: '2099-06-12T12:00:00+00:00' };
    const { revoke } = renderTab({ secrets: [later, expired] });
    expect(screen.getByText('EXAMPLE_API_KEY')).toHaveClass('block');
    const note = screen.getAllByRole('button', { name: 'Edit note' })[0]!;
    expect(note).toHaveTextContent('for the example API');
    expect(note).toHaveClass('text-foreground-muted');
    expect(screen.getByText('Variable')).toBeInTheDocument();
    expect(screen.getByText('Expires 12 Jun 2099')).toBeInTheDocument();
    expect(screen.getByText('File')).toBeInTheDocument();
    expect(screen.getByText('Expired')).toBeInTheDocument();
    await userEvent.click(
      within(await openMenu('EXAMPLE_API_KEY')).getByRole('menuitem', { name: 'Revoke' })
    );
    expect(revoke).not.toHaveBeenCalled();
    await userEvent.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Revoke' })
    );
    expect(revoke).toHaveBeenCalledWith('secret-1');
  });

  it("lists the agent's requests, declines one, and gives one from the form prefilled", async () => {
    const request: AgentSecretRequest = {
      request_id: 'request-1',
      agent_id: 'agent-1',
      agent_name: 'Helper',
      name: 'EXAMPLE_MCP_TOKEN',
      purpose: 'to reach the example MCP server',
      requested_at: '2026-12-01T00:00:00+00:00',
      expires_at: '2026-12-08T00:00:00+00:00',
    };
    const other = { ...request, request_id: 'request-2', agent_id: 'agent-2' };
    const { declineRequest, give } = renderTab({ requests: [request, other] });

    expect(screen.getAllByRole('button', { name: 'Decline' })).toHaveLength(1);
    await userEvent.click(screen.getByRole('button', { name: 'Decline' }));
    expect(declineRequest).toHaveBeenCalledWith('request-1');

    await userEvent.click(screen.getByRole('button', { name: 'Give' }));
    expect(screen.getByRole('heading', { name: 'Give EXAMPLE_MCP_TOKEN' })).toBeInTheDocument();
    expect(screen.getByLabelText('Name')).toHaveValue('EXAMPLE_MCP_TOKEN');
    await userEvent.click(screen.getByRole('button', { name: /More options/ }));
    expect(screen.getByLabelText('Note')).toHaveValue('to reach the example MCP server');
    expect(screen.queryByLabelText(/MCP server URL/)).toBeNull();
    expect(screen.queryByLabelText(/Header/)).toBeNull();

    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    expect(
      screen.getByText('The agent gets it as the variable EXAMPLE_MCP_TOKEN.')
    ).toBeInTheDocument();
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(give.mock.calls[0]![0]).toMatchObject({ name: 'EXAMPLE_MCP_TOKEN', delivery: 'env' });
  });

  it('warns when an answer was saved but the agent could not be told', async () => {
    const request: AgentSecretRequest = {
      request_id: 'request-1',
      agent_id: 'agent-1',
      agent_name: 'Helper',
      name: 'EXAMPLE_API_KEY',
      purpose: 'for the example API',
      requested_at: '2026-12-01T00:00:00+00:00',
      expires_at: '2026-12-08T00:00:00+00:00',
    };
    renderTab({ requests: [request], declineRequest: async () => ({ agentTold: false }) });
    expect(screen.queryByText(UNTOLD)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Decline' }));
    expect(await screen.findByText(UNTOLD)).toBeInTheDocument();
  });

  it('warns when a grant answered a request but the agent could not be told', async () => {
    renderTab({ give: async () => ({ agentTold: false }) });
    await openAdd();
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(await screen.findByText(UNTOLD)).toBeInTheDocument();
  });

  it('blocks a reserved name as it is typed', async () => {
    renderTab();
    await openAdd();
    await userEvent.type(screen.getByLabelText('Name'), 'SWITCH_TOKEN');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    expect(await screen.findByText('SWITCH_TOKEN is reserved for Switch.')).toBeInTheDocument();
    expect(submit()).toBeDisabled();
  });

  it('gives a new secret once, closes, and keeps no value', async () => {
    const { give } = renderTab();
    await openAdd();
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(give).toHaveBeenCalledWith({
      name: 'EXAMPLE_API_KEY',
      value: VALUE,
      note: '',
      expiresAt: null,
      delivery: 'env',
      sessionMaxSeconds: 86400,
    });
    expect(
      await screen.findByText('EXAMPLE_API_KEY was given to Helper. Its next session gets it.')
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.body.innerHTML).not.toContain(VALUE);
  });

  it('gives a PEM value as a file', async () => {
    const { give } = renderTab();
    await openAdd();
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_CERT');
    await userEvent.type(screen.getByLabelText('Value'), '-----BEGIN CERTIFICATE-----');
    expect(
      screen.getByText('The agent gets it as a file named EXAMPLE_CERT in its secrets folder.')
    ).toBeInTheDocument();
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(give.mock.calls[0]![0]).toMatchObject({ delivery: 'file' });
  });

  it('clears the value after a refusal too, and shows the refusal', async () => {
    renderTab({
      give: async () => {
        throw new Error('The agent’s machine has no key to seal a secret to yet.');
      },
    });
    await openAdd();
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(await screen.findByText(/has no key to seal a secret to yet/)).toBeInTheDocument();
    expect(screen.getByLabelText('Value')).toHaveValue('');
  });

  it('reuses a secret the owner has by name, with its own note and expiry', async () => {
    const { give } = renderTab({ secrets: [{ ...OWNED, grants: [] }] });
    await openAdd();
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    expect(screen.getByText(/You already have EXAMPLE_API_KEY/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /More options/ }));
    expect(screen.queryByLabelText('Note')).toBeNull();
    expect(screen.getByLabelText('Longest session (hours)')).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(give.mock.calls[0]![0]).toMatchObject({
      note: 'for the example API',
      expiresAt: '2026-12-31T00:00:00+00:00',
    });
  });

  it('cannot add without a key to seal to, or a machine, and says why', () => {
    renderTab({ ready: false });
    expect(screen.getByText('Sealed to build-box’s key.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add secret' })).toBeDisabled();
    cleanup();
    renderTab({ machineName: null });
    expect(screen.getByText(/runs on no machine/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add secret' })).toBeDisabled();
  });

  it('keeps recent use folded until asked for', async () => {
    renderTab({
      deliveries: [
        {
          id: 'delivery-1',
          agent_id: 'agent-1',
          controller_id: 'controller-1',
          secret_id: 'secret-1',
          secret_name: 'EXAMPLE_API_KEY',
          grant_revision: 1,
          session_id: 'session-1',
          delivered_at: '2026-12-01T00:00:00+00:00',
        },
      ],
    });
    expect(screen.queryByText('session-1')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: /Recent use/ }));
    expect(screen.getByText('session-1')).toBeInTheDocument();
  });

  it('shows an empty state with the add button when nothing is given', () => {
    renderTab();
    expect(screen.getByText('No secrets yet')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add secret' })).toBeEnabled();
  });

  it('lists the owner’s secrets no agent holds, and deletes one after asking', async () => {
    const { deleteSecret } = renderTab({
      secrets: [OWNED, { ...OWNED, id: 'secret-2', name: 'UNUSED_KEY', grants: [] }],
    });
    const list = screen.getByText('Not given to any agent').parentElement as HTMLElement;
    expect(within(list).getByText('UNUSED_KEY')).toBeInTheDocument();
    expect(within(list).queryByText('EXAMPLE_API_KEY')).toBeNull();
    await userEvent.click(
      within(await openMenu('UNUSED_KEY')).getByRole('menuitem', { name: 'Delete' })
    );
    await userEvent.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete' })
    );
    expect(deleteSecret).toHaveBeenCalledWith('secret-2');
  });

  it('changes an expiry after saying it revokes every grant, and says what it revoked', async () => {
    const { setExpiry } = renderTab({
      secrets: [OWNED],
      setExpiry: async () => ({
        revoked_grants: 1,
        message: '1 grant of EXAMPLE_API_KEY was revoked.',
      }),
    });
    await userEvent.click(
      within(await openMenu('EXAMPLE_API_KEY')).getByRole('menuitem', { name: 'Edit expiry…' })
    );
    const dialog = await screen.findByRole('dialog');
    expect(
      within(dialog).getByText(/revokes EXAMPLE_API_KEY from every agent that holds it/)
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/does not revoke the key at its vendor/)).toBeInTheDocument();
    await userEvent.clear(within(dialog).getByLabelText('Expires (empty for never)'));
    await userEvent.click(within(dialog).getByRole('button', { name: 'Change expiry' }));
    expect(setExpiry).toHaveBeenCalledWith('secret-1', null);
    expect(await screen.findByText('1 grant of EXAMPLE_API_KEY was revoked.')).toBeInTheDocument();
  });

  it('keeps the note, expiry and session limit under More options, and says an expiry stops delivery only', async () => {
    renderTab();
    await openAdd();
    const more = screen.getByRole('button', { name: /More options/ });
    expect(more).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByLabelText('Expires (optional)')).toBeNull();
    await userEvent.click(more);
    expect(screen.getByLabelText('Expires (optional)')).toBeInTheDocument();
    expect(screen.getByLabelText('Longest session (hours)')).toHaveValue(24);
    expect(screen.getByText(/does not revoke the key at its vendor/)).toBeInTheDocument();
  });

  it('shows one callout with the warnings that apply', async () => {
    renderTab({ addressingOpen: true, cloud: true });
    await openAdd();
    const alert = screen.getByText(/can leak it/).closest('[role="alert"]') as HTMLElement;
    expect(within(alert).getByText(/Other people who can address Helper/)).toBeInTheDocument();
    expect(within(alert).getByText(/cloud machine can read its secrets/)).toBeInTheDocument();
    expect(within(alert).getByText(/Use short-lived keys/)).toBeInTheDocument();
    expect(screen.getByText('The agent gets it as the variable NAME.')).toBeInTheDocument();
  });
});

describe('secret warnings', () => {
  it('says only that the model can read it, for an expiring secret on an owner-only agent on the owner’s machine', () => {
    expect(
      secretWarnings({ agentName: 'Helper', addressingOpen: false, cloud: false, expires: true })
    ).toEqual(["Helper's model can read this value and can leak it."]);
  });
});

describe('inferDelivery', () => {
  it('gives a file for several lines, PEM or JSON, and a variable otherwise', () => {
    expect(inferDelivery('placeholder-not-a-real-key')).toBe('env');
    expect(inferDelivery('placeholder-not-a-real-key\n')).toBe('env');
    expect(inferDelivery('line one\nline two')).toBe('file');
    expect(inferDelivery('-----BEGIN PRIVATE KEY-----')).toBe('file');
    expect(inferDelivery('{"type": "service_account"}')).toBe('file');
    expect(inferDelivery('["a"]')).toBe('file');
    expect(inferDelivery('{not json')).toBe('env');
  });
});
