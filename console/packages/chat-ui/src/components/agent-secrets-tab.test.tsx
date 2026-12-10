import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  AgentSecret,
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
  SecretExpiryChange,
} from '../contracts/agent-secrets';
import { AgentSecretsTab, secretWarnings, UNTOLD } from './agent-secrets-tab';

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
      delivery: 'hidden',
      revision: 1,
      scope: { sessionMaxSeconds: 86400, url: 'https://mcp.example.com/mcp' },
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
        deliveries={read([])}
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

const submit = () => screen.getByRole('button', { name: 'Give secret' });

describe("an agent's Secrets section", () => {
  it('lists what is given to the agent, and revokes only after asking', async () => {
    const { revoke } = renderTab({ secrets: [OWNED] });
    expect(screen.getByText('EXAMPLE_API_KEY')).toHaveClass('block');
    expect(screen.getByRole('button', { name: 'Edit note' })).toHaveTextContent(
      'for the example API'
    );
    expect(screen.getByRole('button', { name: 'Edit note' })).toHaveClass('text-foreground-muted');
    expect(screen.getByText(/Hidden: https:\/\/mcp\.example\.com\/mcp/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Revoke' }));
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
      delivery: 'hidden',
      requested_at: '2026-12-01T00:00:00+00:00',
      expires_at: '2026-12-08T00:00:00+00:00',
    };
    const other = { ...request, request_id: 'request-2', agent_id: 'agent-2' };
    const { declineRequest } = renderTab({ requests: [request, other] });

    expect(screen.getAllByRole('button', { name: 'Decline' })).toHaveLength(1);
    await userEvent.click(screen.getByRole('button', { name: 'Decline' }));
    expect(declineRequest).toHaveBeenCalledWith('request-1');

    await userEvent.click(screen.getByRole('button', { name: 'Give' }));
    expect(screen.getByLabelText('Name')).toHaveValue('EXAMPLE_MCP_TOKEN');
    expect(screen.getByLabelText('Note')).toHaveValue('to reach the example MCP server');
    expect(screen.getByLabelText('MCP server URL')).toBeInTheDocument();
  });

  it('warns when an answer was saved but the agent could not be told', async () => {
    const request: AgentSecretRequest = {
      request_id: 'request-1',
      agent_id: 'agent-1',
      agent_name: 'Helper',
      name: 'EXAMPLE_API_KEY',
      purpose: 'for the example API',
      delivery: 'visible',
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
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(await screen.findByText(UNTOLD)).toBeInTheDocument();
  });

  it('blocks a reserved name as it is typed', async () => {
    renderTab();
    await userEvent.type(screen.getByLabelText('Name'), 'SWITCH_TOKEN');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    expect(await screen.findByText('SWITCH_TOKEN is reserved for Switch.')).toBeInTheDocument();
    expect(submit()).toBeDisabled();
  });

  it('gives a new secret once, and clears the value after', async () => {
    const { give } = renderTab();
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
      hidden: null,
    });
    await waitFor(() => expect(screen.getByLabelText('Value')).toHaveValue(''));
    expect(document.body.textContent).not.toContain(VALUE);
  });

  it('clears the value after a refusal too, and shows the refusal', async () => {
    renderTab({
      give: async () => {
        throw new Error('The agent’s machine has no key to seal a secret to yet.');
      },
    });
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(await screen.findByText(/has no key to seal a secret to yet/)).toBeInTheDocument();
    expect(screen.getByLabelText('Value')).toHaveValue('');
  });

  it('prefills a hidden server’s header with the name, and sends its address', async () => {
    const { give } = renderTab();
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await userEvent.click(screen.getByRole('button', { name: 'Hidden MCP server' }));
    expect(screen.getByLabelText('Header value')).toHaveValue('Bearer {EXAMPLE_API_KEY}');
    expect(submit()).toBeDisabled();
    await userEvent.type(screen.getByLabelText('MCP server URL'), 'https://mcp.example.com/mcp');
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(give.mock.calls[0]![0]).toMatchObject({
      delivery: 'hidden',
      hidden: {
        url: 'https://mcp.example.com/mcp',
        headerName: 'Authorization',
        headerTemplate: 'Bearer {EXAMPLE_API_KEY}',
      },
    });
  });

  it('reuses a secret the owner has by name, with its own note and expiry', async () => {
    const { give } = renderTab({ secrets: [{ ...OWNED, grants: [] }] });
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    expect(screen.getByText(/You already have EXAMPLE_API_KEY/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Note')).toBeNull();
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    await waitFor(() => expect(submit()).toBeEnabled());
    await userEvent.click(submit());
    expect(give.mock.calls[0]![0]).toMatchObject({
      note: 'for the example API',
      expiresAt: '2026-12-31T00:00:00+00:00',
    });
  });

  it('cannot give without a key to seal to, or a machine', async () => {
    renderTab({ ready: false });
    await userEvent.type(screen.getByLabelText('Name'), 'EXAMPLE_API_KEY');
    await userEvent.type(screen.getByLabelText('Value'), VALUE);
    expect(submit()).toBeDisabled();
    cleanup();
    renderTab({ machineName: null });
    expect(screen.getByText(/runs on no machine/)).toBeInTheDocument();
    expect(submit()).toBeDisabled();
  });

  it('lists the owner’s secrets no agent holds, and deletes one after asking', async () => {
    const { deleteSecret } = renderTab({
      secrets: [OWNED, { ...OWNED, id: 'secret-2', name: 'UNUSED_KEY', grants: [] }],
    });
    const list = screen.getByText('Not given to any agent').parentElement as HTMLElement;
    expect(within(list).getByText('UNUSED_KEY')).toBeInTheDocument();
    expect(within(list).queryByText('EXAMPLE_API_KEY')).toBeNull();
    await userEvent.click(within(list).getByRole('button', { name: 'Delete' }));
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
    await userEvent.click(screen.getByRole('button', { name: 'Expiry' }));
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

  it('says an expiry stops delivery only', () => {
    renderTab();
    expect(screen.getByText(/only stops Switch delivering it/)).toBeInTheDocument();
  });

  it('shows the warnings that apply', async () => {
    renderTab({ addressingOpen: true, cloud: true });
    const alert = screen.getByText(/could leak it/).closest('[role="alert"]') as HTMLElement;
    expect(within(alert).getByText(/Others who can address Helper/)).toBeInTheDocument();
    expect(within(alert).getByText(/cloud machine can read its secrets/)).toBeInTheDocument();
    expect(within(alert).getByText(/prefer short-lived keys/)).toBeInTheDocument();
  });
});

describe('secret warnings', () => {
  it('says only what hidden mode cannot hide, for an expiring secret on an owner-only agent on the owner’s machine', () => {
    expect(
      secretWarnings({
        agentName: 'Helper',
        delivery: 'hidden',
        addressingOpen: false,
        cloud: false,
        expires: true,
      })
    ).toEqual([
      "Hidden keeps the value out of Helper's environment, its files and the model's context, but a shell running as the same OS user can still read it, and the agent can make the server do anything the key allows: give it a narrowly scoped key.",
    ]);
  });
});
