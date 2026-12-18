import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { BrowserSignInState } from '../contracts/machine-logins';
import { browserSignInAccount } from '../model/buddy-setup';
import { modelKeyOn, providerLoginKinds } from '../model/provider-catalogue';
import { registeredSupport } from '../model/registered-provider-support.testing';
import { GiveMachineLogin, type OperationOutcome } from './give-machine-login';
import {
  type MachineProviderRow,
  type MachineProvidersAccess,
  type MachineProvidersHost,
  MachineProvidersTable,
} from './machine-providers';

const KEY = ['machines-of', 'server-1'] as const;

const SERVICE_ACCOUNT_KEY = JSON.stringify({
  type: 'service_account',
  client_email: 'vertex@acme-ai.iam.gserviceaccount.com',
  private_key: 'not-a-real-key',
});

const GOOGLE_SIGN_IN = JSON.stringify({
  type: 'authorized_user',
  client_id: 'client',
  client_secret: 'not-a-real-secret',
  refresh_token: 'not-a-real-token',
});

const ONLINE: MachineProvidersAccess = { kind: 'online' };

afterEach(cleanup);

function row(extra: Partial<MachineProviderRow> = {}): MachineProviderRow {
  return {
    provider: 'claude',
    name: 'Claude',
    icon: null,
    installed: true,
    version: '2.1.0',
    signIn: { tone: 'warning', label: 'Not signed in', detail: 'no credentials' },
    source: null,
    checked: { label: '5 min ago', title: 'yesterday' },
    canGive: true,
    givesOwnLogin: false,
    canRecheck: true,
    canRemove: false,
    removesGivenOnly: false,
    ...extra,
  };
}

/** Counts reads of the app's machines, kept under `[...KEY, 'machines']` as the table expects. */
function Machines({ read }: { read: () => string }) {
  const machines = useQuery({ queryKey: [...KEY, 'machines'], queryFn: read });
  return <p>machines: {machines.data}</p>;
}

function renderWith(node: React.ReactNode, read = vi.fn(() => 'read')) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Machines read={read} />
      {node}
    </QueryClientProvider>
  );
  return read;
}

/** Stands in for the app's Sign in form: sends only once `ready` lets it, and says how that went. */
function LoginForm({ onClose, ready }: { onClose: () => void; ready: () => Promise<void> }) {
  const [said, setSaid] = useState<string | null>(null);
  return (
    <div>
      <button type="button" onClick={onClose}>
        the login form
      </button>
      <button
        type="button"
        onClick={() =>
          ready().then(
            () => setSaid('login sent'),
            (error: Error) => setSaid(error.message)
          )
        }
      >
        send the login
      </button>
      {said && <p>{said}</p>}
    </div>
  );
}

/** The table on Switch Cloud, with `access` changeable afterwards. */
function renderTable(access: MachineProvidersAccess, app: MachineProvidersHost) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const node = (current: MachineProvidersAccess) => (
    <QueryClientProvider client={client}>
      <MachineProvidersTable
        access={current}
        machineName="Switch Cloud"
        rows={[row()]}
        host={app}
      />
    </QueryClientProvider>
  );
  const view = render(node(access));
  return { rerender: (next: MachineProvidersAccess) => view.rerender(node(next)) };
}

function host(extra: Partial<MachineProvidersHost> = {}): MachineProvidersHost {
  return {
    queryKey: KEY,
    recheck: vi.fn(async () => 'op-1'),
    recheckOutcome: vi.fn(async (): Promise<OperationOutcome> => ({ state: 'succeeded' })),
    giveLogin: (_provider, onClose, ready) => <LoginForm onClose={onClose} ready={ready} />,
    failureText: (error, fallback) => `${fallback} ${(error as Error).message}`,
    ...extra,
  };
}

describe('MachineProvidersTable', () => {
  it('lists installed providers first, each with its sign-in, where it comes from and when it was checked', () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[
          row({
            provider: 'cursor',
            name: 'Cursor',
            installed: false,
            version: null,
            canGive: false,
            canRecheck: false,
          }),
          row({
            signIn: { tone: 'ok', label: 'Signed in', detail: null },
            source: 'On the device',
            canGive: false,
          }),
        ]}
        host={host()}
      />
    );
    const rows = screen.getAllByRole('row').slice(1);
    expect(rows.map((each) => each.textContent)).toEqual([
      'ClaudeInstalled · v2.1.0Signed inOn the device5 min agoRecheck',
      'CursorNot installed——5 min ago',
    ]);
  });

  it('says so when the machine has reported nothing', () => {
    renderWith(
      <MachineProvidersTable access={ONLINE} machineName="laptop" rows={[]} host={host()} />
    );
    expect(screen.getByText('Not reported yet.')).toBeInTheDocument();
  });

  it('rechecks a provider, shows it checking, and reads the machines again once it is done', async () => {
    let finish: (outcome: OperationOutcome) => void = () => {};
    const app = host({
      recheckOutcome: vi.fn(
        () =>
          new Promise<OperationOutcome>((resolve) => {
            finish = resolve;
          })
      ),
    });
    const read = renderWith(
      <MachineProvidersTable access={ONLINE} machineName="laptop" rows={[row()]} host={app} />
    );
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));

    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on laptop' }));
    expect(app.recheck).toHaveBeenCalledWith('claude');
    await waitFor(() => expect(app.recheckOutcome).toHaveBeenCalledWith('op-1'));
    expect(screen.getByText('Checking…')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Recheck Claude on laptop' })).toBeDisabled();

    finish({ state: 'succeeded' });
    await waitFor(() => expect(screen.getByText('Not signed in')).toBeInTheDocument());
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  });

  it('rechecks a provider reported not installed, showing it checking', async () => {
    let finish: (outcome: OperationOutcome) => void = () => {};
    const app = host({
      recheckOutcome: vi.fn(
        () =>
          new Promise<OperationOutcome>((resolve) => {
            finish = resolve;
          })
      ),
    });
    const read = renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[
          row({ provider: 'kiro', name: 'Kiro', installed: false, version: null, canGive: false }),
        ]}
        host={app}
      />
    );
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    expect(screen.getAllByRole('row')[1]).toHaveTextContent('Not installed');

    await userEvent.click(screen.getByRole('button', { name: 'Recheck Kiro on laptop' }));
    expect(app.recheck).toHaveBeenCalledWith('kiro');
    await waitFor(() => expect(screen.getByText('Checking…')).toBeInTheDocument());

    finish({ state: 'succeeded' });
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('Checking…')).toBeNull();
  });

  it('shows why a recheck failed, in the machine’s words or the app’s', async () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[row()]}
        host={host({
          recheckOutcome: async () => ({ state: 'failed', message: 'laptop did not answer.' }),
        })}
      />
    );
    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on laptop' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('laptop did not answer.');

    const refused = vi.fn(async () => {
      throw new Error('Refused.');
    });
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="desk"
        rows={[row()]}
        host={host({ recheck: refused })}
      />
    );
    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on desk' }));
    expect(
      await screen.findByText('Could not ask desk to check Claude. Refused.')
    ).toBeInTheDocument();
  });

  it('opens the app’s login form for a provider it can give one to, and closes it', async () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[row(), row({ provider: 'codex', name: 'Codex', canGive: false, canRecheck: false })]}
        host={host()}
      />
    );
    const [claude, codex] = screen.getAllByRole('row').slice(1);
    expect(within(codex!).queryByRole('button', { name: /^Sign in$/ })).toBeNull();
    expect(within(codex!).queryByRole('button', { name: /Recheck/ })).toBeNull();

    await userEvent.click(within(claude!).getByRole('button', { name: /^Sign in$/ }));
    await userEvent.click(screen.getByRole('button', { name: 'the login form' }));
    expect(screen.queryByRole('button', { name: 'the login form' })).toBeNull();
  });

  it('says Use its own login, not Sign in, for a provider signed in on a box model login', async () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="Switch Cloud"
        rows={[
          row({
            signIn: { tone: 'ok', label: 'Signed in', detail: null },
            source: "Uses the box's Vertex AI login",
            givesOwnLogin: true,
          }),
        ]}
        host={host()}
      />
    );
    const [claude] = screen.getAllByRole('row').slice(1);
    expect(within(claude!).queryByRole('button', { name: /^Sign in$/ })).toBeNull();
    await userEvent.click(within(claude!).getByRole('button', { name: 'Use its own login' }));
    expect(screen.getByRole('button', { name: 'the login form' })).toBeTruthy();
  });

  it('says Checking… after a removal until the machine reports a check made since', async () => {
    const before = { label: '5 min ago', title: 'earlier', at: '2026-01-01T00:00:00Z' };
    const signedIn = row({
      signIn: { tone: 'ok', label: 'Signed in', detail: null },
      canRemove: true,
      checked: before,
    });
    const app = host({ removeLogin: vi.fn(async () => {}) });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const table = (rows: MachineProviderRow[]) => (
      <QueryClientProvider client={client}>
        <MachineProvidersTable access={ONLINE} machineName="laptop" rows={rows} host={app} />
      </QueryClientProvider>
    );
    const view = render(table([signedIn]));
    await userEvent.click(
      screen.getByRole('button', { name: "Remove Claude's login from laptop" })
    );
    await userEvent.click(screen.getByRole('button', { name: 'Remove login' }));
    // The machine's report is still the one from before the removal.
    expect(await screen.findByText('Checking…')).toBeInTheDocument();
    expect(screen.queryByText('Signed in')).toBeNull();
    view.rerender(
      table([
        row({
          signIn: { tone: 'warning', label: 'Not signed in', detail: null },
          checked: {
            label: 'Just now',
            title: 'now',
            at: new Date(Date.now() + 1000).toISOString(),
          },
        }),
      ])
    );
    expect(await screen.findByText('Not signed in')).toBeInTheDocument();
    expect(screen.queryByText('Checking…')).toBeNull();
  });

  it('removes a login Switch gave, only once confirmed, then reads the machines again', async () => {
    const removeLogin = vi.fn(async () => {});
    const read = renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[
          row({ signIn: { tone: 'ok', label: 'Signed in', detail: null }, canRemove: true }),
          row({ provider: 'codex', name: 'Codex' }),
        ]}
        host={host({ removeLogin })}
      />
    );
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    const [claude, codex] = screen.getAllByRole('row').slice(1);
    expect(within(codex!).queryByRole('button', { name: /Remove/ })).toBeNull();

    await userEvent.click(
      within(claude!).getByRole('button', { name: "Remove Claude's login from laptop" })
    );
    expect(screen.getByText("Remove Claude's login from laptop?")).toBeInTheDocument();
    expect(screen.getByText(/Claude agents on laptop stop working/)).toBeInTheDocument();
    expect(removeLogin).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Remove login' }));
    await waitFor(() => expect(removeLogin).toHaveBeenCalledWith('claude'));
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByText("Remove Claude's login from laptop?")).toBeNull()
    );
  });

  it('says a box model login takes over when one fits the provider whose login is removed', async () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="Switch Cloud"
        rows={[
          row({
            signIn: { tone: 'ok', label: 'Signed in', detail: null },
            canRemove: true,
            takeover: 'amazon-bedrock',
          }),
        ]}
        host={host({ removeLogin: vi.fn(async () => {}) })}
      />
    );
    await userEvent.click(
      screen.getByRole('button', { name: "Remove Claude's login from Switch Cloud" })
    );
    expect(
      screen.getByText(/Claude agents on Switch Cloud switch to the box’s Amazon Bedrock login\./)
    ).toBeInTheDocument();
    expect(screen.queryByText(/stop working/)).toBeNull();
  });

  it('says a Remove beside a sign-in the machine keeps takes back only the login Switch gave', async () => {
    const removeLogin = vi.fn(async () => {});
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="Switch Cloud"
        rows={[
          row({
            provider: 'antigravity',
            name: 'Antigravity',
            signIn: { tone: 'ok', label: 'Signed in', detail: null },
            canRemove: true,
            removesGivenOnly: true,
          }),
        ]}
        host={host({ removeLogin })}
      />
    );
    await userEvent.click(
      screen.getByRole('button', { name: "Remove Antigravity's login from Switch Cloud" })
    );
    expect(
      screen.getByText(
        'This takes back the login Switch gave Antigravity, which it isn’t using. Antigravity keeps its own sign-in on Switch Cloud, so its agents keep working; Remove again to sign that out.'
      )
    ).toBeInTheDocument();
    expect(screen.queryByText(/stop working/)).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Remove login' }));
    await waitFor(() => expect(removeLogin).toHaveBeenCalledWith('antigravity'));
  });

  it('offers no Remove where the app can’t remove logins', () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[row({ canRemove: true })]}
        host={host()}
      />
    );
    expect(screen.queryByRole('button', { name: /Remove/ })).toBeNull();
  });

  it('says where a sign-in made on the machine itself comes from, on hover', () => {
    renderWith(
      <MachineProvidersTable
        access={ONLINE}
        machineName="laptop"
        rows={[row({ source: 'On the device', sourceDetail: 'Sign out there.' })]}
        host={host()}
      />
    );
    expect(screen.getByText('On the device')).toHaveAttribute('title', 'Sign out there.');
  });

  it('offers nothing on a computer that is not connected', () => {
    renderWith(
      <MachineProvidersTable
        access={{ kind: 'offline' }}
        machineName="laptop"
        rows={[row()]}
        host={host()}
      />
    );
    expect(screen.queryByRole('button', { name: /^Sign in$/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Recheck/ })).toBeNull();
  });

  it('rechecks on Switch Cloud asleep at once, saying it is waking up meanwhile', async () => {
    const app = host({ recheckOutcome: () => new Promise<OperationOutcome>(() => {}) });
    renderWith(
      <MachineProvidersTable
        access={{ kind: 'waking' }}
        machineName="Switch Cloud"
        rows={[row()]}
        host={app}
      />
    );
    expect(screen.queryByRole('status')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on Switch Cloud' }));
    expect(app.recheck).toHaveBeenCalledWith('claude');
    expect(await screen.findByRole('status')).toHaveTextContent('Switch Cloud is waking up');

    await userEvent.click(screen.getByRole('button', { name: /^Sign in$/ }));
    expect(screen.getByRole('button', { name: 'the login form' })).toBeInTheDocument();
  });

  it('asks before starting Switch Cloud its owner stopped, then goes on with the recheck', async () => {
    const start = vi.fn(async () => undefined);
    const app = host();
    renderWith(
      <MachineProvidersTable
        access={{ kind: 'start', start }}
        machineName="Switch Cloud"
        rows={[row()]}
        host={app}
      />
    );
    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on Switch Cloud' }));
    const asked = await screen.findByRole('dialog', { name: 'Start Switch Cloud?' });
    expect(asked).toHaveTextContent('Switch Cloud is stopped. Start it to check Claude');

    await userEvent.click(within(asked).getByRole('button', { name: 'Cancel' }));
    expect(start).not.toHaveBeenCalled();
    expect(app.recheck).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on Switch Cloud' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Start and recheck' }));
    expect(start).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(app.recheck).toHaveBeenCalledWith('claude'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('opens the Sign in form at once on Switch Cloud stopped, and asks to start it only when it sends', async () => {
    const start = vi.fn(async () => undefined);
    renderWith(
      <MachineProvidersTable
        access={{ kind: 'start', start }}
        machineName="Switch Cloud"
        rows={[row()]}
        host={host()}
      />
    );
    await userEvent.click(screen.getByRole('button', { name: /^Sign in$/ }));
    expect(screen.queryByRole('dialog')).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: 'send the login' }));
    const asked = await screen.findByRole('dialog', { name: 'Start Switch Cloud?' });
    expect(asked).toHaveTextContent('Start it to sign in Claude');
    await userEvent.click(within(asked).getByRole('button', { name: 'Cancel' }));
    expect(
      await screen.findByText('Switch Cloud was not started, so nothing was sent.')
    ).toBeInTheDocument();
    expect(start).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole('button', { name: 'send the login' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Start and sign in' }));
    expect(start).toHaveBeenCalledTimes(1);
    expect(await screen.findByText('login sent')).toBeInTheDocument();
  });

  it('says so when Switch Cloud stopped under a recheck, and starts it to finish', async () => {
    const start = vi.fn(async () => undefined);
    const app = host({ recheckOutcome: () => new Promise<OperationOutcome>(() => {}) });
    const { rerender } = renderTable({ kind: 'online' }, app);
    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on Switch Cloud' }));
    rerender({ kind: 'start', start });
    expect(
      await screen.findByText(/Switch Cloud stopped before it checked Claude/)
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Start Switch Cloud' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Start' }));
    expect(start).toHaveBeenCalledTimes(1);
    expect(app.recheck).toHaveBeenCalledTimes(1);
  });

  it('says why Switch Cloud nobody here can start is out of reach, and asks it nothing', async () => {
    const app = host();
    renderWith(
      <MachineProvidersTable
        access={{ kind: 'blocked', reason: 'an administrator stopped it.' }}
        machineName="Switch Cloud"
        rows={[row()]}
        host={app}
      />
    );
    await userEvent.click(screen.getByRole('button', { name: 'Recheck Claude on Switch Cloud' }));
    expect(
      await screen.findByRole('dialog', { name: "Switch Cloud can't be reached" })
    ).toHaveTextContent("Switch can't check Claude on Switch Cloud: an administrator stopped it.");
    expect(app.recheck).not.toHaveBeenCalled();
  });
});

describe('GiveMachineLogin', () => {
  function form(extra: Partial<React.ComponentProps<typeof GiveMachineLogin>> = {}) {
    const props: React.ComponentProps<typeof GiveMachineLogin> = {
      machineName: 'laptop',
      provider: 'claude',
      providerName: 'Claude',
      // Whose account each provider's browser sign-in is with, as the registries say.
      account: browserSignInAccount(
        registeredSupport(extra.provider ?? 'claude'),
        extra.providerName ?? 'Claude'
      ),
      kinds: [
        { value: 'api-key', label: 'API key' },
        { value: 'vertex', label: 'Vertex AI' },
      ],
      modelKey: null,
      thisComputer: false,
      browser: null,
      browserNote: null,
      queryKey: KEY,
      give: vi.fn(async () => 'op-9'),
      outcome: vi.fn(async (): Promise<OperationOutcome> => ({ state: 'succeeded' })),
      withdraw: vi.fn(async () => undefined),
      failureText: (_error, fallback) => fallback,
      sealing: null,
      onClose: vi.fn(),
      ...extra,
    };
    return props;
  }

  it('gives a model provider key with the model the CLI needs, held back until it has one', async () => {
    const give = vi.fn(async () => 'op-10');
    const goose = registeredSupport('goose');
    renderWith(
      <GiveMachineLogin
        {...form({
          provider: 'goose',
          providerName: 'Goose',
          kinds: providerLoginKinds(goose, true),
          modelKey: goose.modelKey,
          give,
        })}
      />
    );
    expect(screen.getByText(/Goose runs on the model provider and model you pick/)).toBeVisible();
    expect(screen.getByRole('combobox', { name: 'Model provider' })).toHaveTextContent('Anthropic');
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-test');
    const signIn = screen.getByRole('button', { name: 'Sign in' });
    expect(signIn).toBeDisabled();
    await userEvent.type(screen.getByLabelText('Model'), 'claude-sonnet-5');
    expect(screen.getByLabelText('Endpoint')).toBeVisible();
    await userEvent.click(signIn);
    expect(give).toHaveBeenCalledWith({
      source: 'model-key',
      provider: 'anthropic',
      key: 'sk-test',
      model: 'claude-sonnet-5',
      baseUrl: '',
      region: '',
      project: '',
    });
  });

  it('says where an OpenAI key goes by whether the form asks for an endpoint: none on Switch Cloud', async () => {
    const qwen = registeredSupport('qwen');
    const props = form({
      provider: 'qwen',
      providerName: 'Qwen Code',
      kinds: providerLoginKinds(qwen, true, true),
      modelKey: modelKeyOn(qwen, true),
    });
    // Qwen takes other model providers' keys too: OpenAI is picked.
    const pickOpenAI = async () => {
      await userEvent.click(screen.getByRole('combobox', { name: 'Model provider' }));
      await userEvent.click(await screen.findByRole('option', { name: 'OpenAI' }));
    };
    renderWith(<GiveMachineLogin {...props} />);
    await pickOpenAI();
    expect(screen.getByRole('combobox', { name: 'Model provider' })).toHaveTextContent('OpenAI');
    expect(screen.getByText('An OpenAI API key, made at platform.openai.com.')).toBeVisible();
    expect(screen.queryByText(/endpoint below/)).toBeNull();
    expect(screen.queryByLabelText('Endpoint')).toBeNull();
    cleanup();

    renderWith(
      <GiveMachineLogin
        {...props}
        kinds={providerLoginKinds(qwen, true)}
        modelKey={modelKeyOn(qwen, false)}
      />
    );
    await pickOpenAI();
    expect(screen.getByText(/speaks OpenAI’s API at the endpoint below/)).toBeVisible();
    expect(screen.getByLabelText('Endpoint')).toBeVisible();
  });

  it("names a provider's own key and where it comes from", () => {
    renderWith(
      <GiveMachineLogin
        {...form({
          provider: 'droid',
          providerName: 'Factory Droid',
          kinds: providerLoginKinds(registeredSupport('droid'), true),
        })}
      />
    );
    expect(screen.getByText(/Paste a Factory API key/)).toBeVisible();
    expect(screen.queryByRole('combobox', { name: 'Model provider' })).toBeNull();
  });

  it('never offers Pi a Claude subscription, and takes an endpoint for Anthropic or OpenAI', () => {
    const pi = registeredSupport('pi');
    renderWith(
      <GiveMachineLogin
        {...form({
          provider: 'pi',
          providerName: 'Pi',
          kinds: providerLoginKinds(pi, true),
          modelKey: pi.modelKey,
        })}
      />
    );
    expect(screen.getByText(/Claude Free, Pro and Max subscriptions cannot be used/)).toBeVisible();
    expect(screen.getByLabelText('Endpoint')).toBeVisible();
    expect(screen.getByText('Model (optional)')).toBeVisible();
  });

  it('keeps the key in its field while the machine checks it, and only the outcome once signed in', async () => {
    let answer: OperationOutcome = { state: 'pending' };
    const props = form({ outcome: vi.fn(async () => answer) });
    renderWith(<GiveMachineLogin {...props} />);
    const field = screen.getByLabelText('API key', { selector: 'input' });
    await userEvent.type(field, 'sk-test');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('Waiting for laptop to check the login…')).toBeInTheDocument();
    // Still there, and locked, while it is checked.
    expect(field).toHaveValue('sk-test');
    expect(field).toBeDisabled();

    answer = { state: 'succeeded' };
    expect(
      await screen.findByText('Claude signs in on laptop.', {}, { timeout: 4000 })
    ).toBeInTheDocument();
    // Nothing left to fill in: no field, no other ways, no Sign in.
    expect(screen.queryByLabelText('API key', { selector: 'input' })).toBeNull();
    expect(screen.queryByLabelText('Claude login')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Sign in' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument();
  });

  it('keeps a refused key in its field, to correct', async () => {
    const props = form({
      outcome: vi.fn(async (): Promise<OperationOutcome> => ({
        state: 'failed',
        message: 'The key was refused.',
      })),
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-typo');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('The key was refused.')).toBeInTheDocument();
    const field = screen.getByLabelText('API key', { selector: 'input' });
    expect(field).toHaveValue('sk-typo');
    expect(field).toBeEnabled();
  });

  it('takes back a login the provider turned down, once, keeping it in its field to correct', async () => {
    const props = form({
      outcome: vi.fn(async (): Promise<OperationOutcome> => ({
        state: 'failed',
        code: 'login_rejected',
        message: 'GitHub Copilot did not accept this token.',
      })),
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'not-a-token');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('GitHub Copilot did not accept this token.')).toBeVisible();
    expect(await screen.findByText('Switch did not keep this login on laptop.')).toBeVisible();
    expect(props.withdraw).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('API key', { selector: 'input' })).toHaveValue('not-a-token');
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled();
  });

  it.each(['provider_login_expired', 'login_not_checked', undefined])(
    'keeps a login the machine could not confirm (%s)',
    async (code) => {
      const props = form({
        outcome: vi.fn(async (): Promise<OperationOutcome> => ({
          state: 'failed',
          message: 'It could not be checked.',
          ...(code ? { code } : {}),
        })),
      });
      renderWith(<GiveMachineLogin {...props} />);
      await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-test');
      await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
      expect(await screen.findByText('It could not be checked.')).toBeVisible();
      expect(props.withdraw).not.toHaveBeenCalled();
      expect(screen.queryByText(/did not keep this login/)).toBeNull();
    }
  );

  it('says so when a turned-down login could not be taken back', async () => {
    const props = form({
      outcome: vi.fn(async (): Promise<OperationOutcome> => ({
        state: 'failed',
        code: 'login_rejected',
        message: 'Refused.',
      })),
      withdraw: vi.fn(async () => {
        throw new Error('offline');
      }),
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-test');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(
      await screen.findByText(
        "Switch could not take this login back from laptop. Remove it from the provider's row."
      )
    ).toBeVisible();
  });

  it('gives the key typed in, says the provider signs in, and reads the machines again', async () => {
    const props = form();
    const read = renderWith(<GiveMachineLogin {...props} />);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeDisabled();

    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-test');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(props.give).toHaveBeenCalledWith({
      source: 'typed',
      kind: 'api-key',
      credential: 'sk-test',
    });
    expect(await screen.findByText('Claude signs in on laptop.')).toBeInTheDocument();
    expect(props.outcome).toHaveBeenCalledWith('op-9');
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument();
  });

  it('offers a browser both Vertex AI logins, recommends a service account key, and sends a pasted one with the project and region', async () => {
    const props = form();
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.click(screen.getByLabelText('Vertex AI'));
    const sources = screen.getByRole('group', { name: 'Google credential' });
    expect(
      within(sources)
        .getAllByRole('button')
        .map((each) => each.textContent)
    ).toEqual(['Service account key (recommended)', 'Your Google Cloud sign-in']);
    expect(screen.getByLabelText('Service account key (recommended)')).toHaveAttribute(
      'aria-pressed',
      'true'
    );
    expect(screen.getByText(/roles\/aiplatform\.user/)).toBeInTheDocument();
    expect(screen.queryByText(/all of your Google Cloud access/)).toBeNull();

    await userEvent.click(screen.getByLabelText('Service account key'));
    await userEvent.paste(SERVICE_ACCOUNT_KEY);
    await userEvent.type(screen.getByLabelText('Google Cloud project'), 'acme-ai');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(props.give).toHaveBeenCalledWith({
      source: 'vertex',
      project: 'acme-ai',
      region: 'global',
      credentials: { from: 'key', json: SERVICE_ACCOUNT_KEY },
    });
  });

  it('holds a Vertex AI login to the one region the machine takes, and says why', async () => {
    const props = form({
      provider: 'antigravity',
      providerName: 'Antigravity',
      vertexRegion: { region: 'europe-west4', why: 'Only at europe-west4 here.' },
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.click(screen.getByLabelText('Vertex AI'));
    expect(screen.getByLabelText('Region')).toBeDisabled();
    expect(screen.getByLabelText('Region')).toHaveValue('europe-west4');
    expect(screen.getByText('Only at europe-west4 here.')).toBeInTheDocument();

    await userEvent.click(screen.getByLabelText('Service account key'));
    await userEvent.paste(SERVICE_ACCOUNT_KEY);
    await userEvent.type(screen.getByLabelText('Google Cloud project'), 'acme-ai');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(props.give).toHaveBeenCalledWith({
      source: 'vertex',
      project: 'acme-ai',
      region: 'europe-west4',
      credentials: { from: 'key', json: SERVICE_ACCOUNT_KEY },
    });
  });

  it('takes the person’s own Google sign-in in a browser as the file gcloud writes, warns what it gives, and sends it', async () => {
    const props = form();
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.click(screen.getByLabelText('Vertex AI'));
    await userEvent.click(screen.getByLabelText('Your Google Cloud sign-in'));

    expect(screen.getByRole('note')).toHaveTextContent(
      'This gives laptop all of your Google Cloud access'
    );
    expect(screen.getByText(/application_default_credentials\.json/)).toBeInTheDocument();
    // The command it names is shown as code, not between backticks.
    const command = screen.getByText('gcloud auth application-default login');
    expect(command.tagName).toBe('CODE');
    expect(command.parentElement!.textContent).not.toContain('`');
    expect(screen.queryByLabelText('Service account key')).toBeNull();
    expect(screen.getByLabelText('Google sign-in file')).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText('Google sign-in'));
    await userEvent.paste(GOOGLE_SIGN_IN);
    await userEvent.type(screen.getByLabelText('Google Cloud project'), 'acme-ai');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(props.give).toHaveBeenCalledWith({
      source: 'vertex',
      project: 'acme-ai',
      region: 'global',
      credentials: { from: 'key', json: GOOGLE_SIGN_IN },
    });
  });

  it('refuses a Google sign-in given as a service account key, and a key given as a sign-in, saying which to choose', async () => {
    const props = form();
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.click(screen.getByLabelText('Vertex AI'));
    await userEvent.type(screen.getByLabelText('Google Cloud project'), 'acme-ai');

    await userEvent.click(screen.getByLabelText('Service account key'));
    await userEvent.paste(GOOGLE_SIGN_IN);
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Choose Your Google Cloud sign-in to give it.'
    );

    await userEvent.click(screen.getByLabelText('Your Google Cloud sign-in'));
    await userEvent.click(screen.getByLabelText('Google sign-in'));
    await userEvent.paste(SERVICE_ACCOUNT_KEY);
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Choose Service account key to give it.'
    );
    expect(props.give).not.toHaveBeenCalled();
  });

  it('reads the person’s own Google sign-in from this computer where the app can', async () => {
    const props = form({ thisComputer: true });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.click(screen.getByLabelText('Vertex AI'));
    await userEvent.click(screen.getByLabelText('Your Google Cloud sign-in'));

    expect(screen.getByText(/made on this computer/)).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent(
      'This gives laptop all of your Google Cloud access'
    );
    expect(screen.queryByLabelText('Google sign-in')).toBeNull();
    await userEvent.type(screen.getByLabelText('Google Cloud project'), 'acme-ai');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(props.give).toHaveBeenCalledWith({
      source: 'vertex',
      project: 'acme-ai',
      region: 'global',
      credentials: { from: 'this-computer' },
    });
  });

  it('shows a login the app refused, and one the machine could not sign in with', async () => {
    const props = form({
      give: vi
        .fn()
        .mockRejectedValueOnce(new Error('That is not a project id.'))
        .mockResolvedValueOnce('op-2'),
      outcome: async () => ({ state: 'failed', message: 'The key was refused.' }),
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'bad');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('That is not a project id.');

    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'bad');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('The key was refused.')).toBeInTheDocument();
  });

  it('leaves a failed attempt behind when another way to sign in is picked', async () => {
    const props = form({
      outcome: async () => ({ state: 'failed', message: 'The key was refused.' }),
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'bad');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('The key was refused.')).toBeInTheDocument();

    await userEvent.click(screen.getByLabelText('Vertex AI'));

    expect(screen.queryByText('The key was refused.')).toBeNull();
  });

  it('gives Codex the sign-in file picked, and refuses a file that is not one', async () => {
    const props = form({
      provider: 'codex',
      providerName: 'Codex',
      kinds: [
        { value: 'api-key', label: 'API key' },
        { value: 'auth-json', label: 'Sign-in file' },
      ],
    });
    renderWith(<GiveMachineLogin {...props} />);
    await userEvent.click(screen.getByLabelText('Sign-in file'));
    expect(screen.queryByLabelText('API key', { selector: 'input' })).toBeNull();
    expect(screen.getByText(/~\/\.codex\/auth\.json/)).toBeInTheDocument();

    const picker = screen.getByLabelText('Codex sign-in file');
    await userEvent.upload(
      picker,
      new File(['not json'], 'broken.json', { type: 'application/json' })
    );
    expect(await screen.findByRole('alert')).toHaveTextContent('broken.json cannot be used.');
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeDisabled();

    const auth = '{"auth_mode":"chatgpt","tokens":{"refresh_token":"placeholder"}}';
    await userEvent.upload(picker, new File([auth], 'auth.json', { type: 'application/json' }));
    expect(await screen.findByText('Read auth.json')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(props.give).toHaveBeenCalledWith({
      source: 'typed',
      kind: 'auth-json',
      credential: auth,
    });
  });

  it('says to update a machine too old for a browser sign-in, beside the key it takes', () => {
    renderWith(
      <GiveMachineLogin
        {...form({ browserNote: 'Update this machine to sign in with a browser.' })}
      />
    );
    expect(screen.getByRole('note')).toHaveTextContent(
      'Update this machine to sign in with a browser.'
    );
    expect(screen.queryByRole('button', { name: 'Start sign-in' })).toBeNull();
    expect(screen.getByLabelText('API key', { selector: 'input' })).toBeInTheDocument();
  });

  describe('signing in through a browser', () => {
    const browserKinds = [
      { value: 'browser' as const, label: 'Sign in with browser' },
      { value: 'setup-token' as const, label: 'Setup token' },
    ];
    const URL = 'https://claude.ai/oauth/authorize?code=true';

    it('starts it first, opens the page, sends the code pasted, and says it signed in', async () => {
      const states: BrowserSignInState[] = [
        { state: 'starting' },
        { state: 'open', url: URL, userCode: null, needsCode: true },
      ];
      let after: BrowserSignInState = { state: 'open', url: URL, userCode: null, needsCode: true };
      const browser = {
        start: vi.fn(async () => 'op-browser'),
        read: vi.fn(async () => states.shift() ?? after),
        openPage: null,
        sendCode: vi.fn(async () => {
          after = { state: 'succeeded' };
        }),
      };
      const read = renderWith(<GiveMachineLogin {...form({ kinds: browserKinds, browser })} />);
      expect(screen.queryByLabelText('Setup token', { selector: 'input' })).toBeNull();

      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      expect(await screen.findByText('Starting sign-in on laptop…')).toBeInTheDocument();
      const page = await screen.findByRole(
        'link',
        { name: /Open sign-in page/ },
        { timeout: 5000 }
      );
      expect(page).toHaveAttribute('href', URL);
      expect(page).toHaveAttribute('target', '_blank');
      expect(page).toHaveAttribute('rel', 'noopener noreferrer');

      await userEvent.type(screen.getByLabelText('Sign-in code'), ' abc#def ');
      await userEvent.click(screen.getByRole('button', { name: 'Send code' }));
      expect(browser.sendCode).toHaveBeenCalledWith('op-browser', 'abc#def');
      expect(
        await screen.findByText('Signed in: Claude signs in on laptop.', {}, { timeout: 5000 })
      ).toBeInTheDocument();
      await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
      expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument();
    });

    it('shows a device code to copy, and offers to start again when it fails', async () => {
      const browser = {
        start: vi.fn(async () => 'op-codex'),
        read: vi
          .fn<() => Promise<BrowserSignInState>>()
          .mockResolvedValueOnce({
            state: 'open',
            url: 'https://auth.openai.com/codex/device',
            userCode: 'ABCD-12345',
            needsCode: false,
          })
          .mockResolvedValue({ state: 'failed', message: 'The device code expired.' }),
        openPage: null,
        sendCode: vi.fn(async () => {}),
      };
      renderWith(
        <GiveMachineLogin
          {...form({
            provider: 'codex',
            providerName: 'Codex',
            kinds: [{ value: 'browser', label: 'Sign in with browser' }],
            browser,
          })}
        />
      );
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      expect(await screen.findByText('ABCD-12345')).toBeInTheDocument();
      expect(screen.queryByLabelText('Sign-in code')).toBeNull();
      expect(
        await screen.findByText('The device code expired.', {}, { timeout: 5000 })
      ).toBeInTheDocument();
      await userEvent.click(screen.getByRole('button', { name: 'Start again' }));
      expect(browser.start).toHaveBeenCalledTimes(2);
    });

    it('waits on a Cursor sign-in with nothing to type, and asks Antigravity for the code or address', async () => {
      const open = (url: string, needsCode: boolean): BrowserSignInState => ({
        state: 'open',
        url,
        userCode: null,
        needsCode,
      });
      const cursor = {
        start: vi.fn(async () => 'op-cursor'),
        read: vi.fn(async () => open('https://cursor.com/loginDeepControl?uuid=u', false)),
        openPage: null,
        sendCode: vi.fn(async () => {}),
      };
      const only = [{ value: 'browser' as const, label: 'Sign in with browser' }];
      renderWith(
        <GiveMachineLogin
          {...form({ provider: 'cursor', providerName: 'Cursor', kinds: only, browser: cursor })}
        />
      );
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      const page = await screen.findByRole('link', { name: /Open sign-in page/ });
      expect(screen.getByText('Sign in with your Cursor account')).toBeInTheDocument();
      expect(screen.queryByLabelText('Sign-in code')).toBeNull();
      // Nothing waits on the person until they have the page.
      expect(screen.queryByText('Waiting for you to finish signing in…')).toBeNull();
      await userEvent.click(page);
      expect(screen.getByText('Waiting for you to finish signing in…')).toBeInTheDocument();
      expect(screen.getByRole('link', { name: /Open the page again/ })).toBeInTheDocument();
      cleanup();

      const agy = {
        start: vi.fn(async () => 'op-agy'),
        read: vi.fn(async () => open('https://accounts.google.com/o/oauth2/auth?x=1', true)),
        openPage: null,
        sendCode: vi.fn(async () => {}),
      };
      renderWith(
        <GiveMachineLogin
          {...form({
            provider: 'antigravity',
            providerName: 'Antigravity',
            kinds: only,
            browser: agy,
          })}
        />
      );
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      expect(await screen.findByText(/full address of the page you landed on/)).toBeInTheDocument();
      await userEvent.type(
        screen.getByLabelText('Sign-in code'),
        'https://antigravity.google/oauth-callback?code=4/x&state=s'
      );
      await userEvent.click(screen.getByRole('button', { name: 'Send code' }));
      expect(agy.sendCode).toHaveBeenCalledWith(
        'op-agy',
        'https://antigravity.google/oauth-callback?code=4/x&state=s'
      );
    });

    it('opens the page by itself, once, where the app opens it, and shows no sealing key', async () => {
      const openPage = vi.fn();
      const browser = {
        start: vi.fn(async () => 'op-browser'),
        read: vi.fn(async (): Promise<BrowserSignInState> => ({
          state: 'open',
          url: URL,
          userCode: null,
          needsCode: true,
        })),
        sendCode: vi.fn(async () => {}),
        openPage,
      };
      renderWith(
        <GiveMachineLogin
          {...form({
            kinds: browserKinds,
            browser,
            sealing: { note: <p>Sealed to the machine’s key</p>, ready: true },
          })}
        />
      );
      expect(screen.queryByText('Sealed to the machine’s key')).toBeNull();
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      const again = await screen.findByRole(
        'link',
        { name: /Open the page again/ },
        { timeout: 5000 }
      );
      expect(
        screen.getByText('Sign in with your Claude account on the page that opened')
      ).toBeInTheDocument();
      expect(openPage).toHaveBeenCalledExactlyOnceWith(URL);
      // Read again while the page stays open: it is not opened a second time.
      await waitFor(() => expect(browser.read).toHaveBeenCalledTimes(2), { timeout: 4000 });
      expect(openPage).toHaveBeenCalledTimes(1);

      await userEvent.click(again);
      expect(openPage).toHaveBeenCalledTimes(2);
      expect(openPage).toHaveBeenLastCalledWith(URL);

      await userEvent.click(screen.getByLabelText('Setup token'));
      expect(screen.getByText('Sealed to the machine’s key')).toBeInTheDocument();
    });

    it('has a device code copied before its page opens, where the app opens it', async () => {
      const writeText = vi.fn(async () => {});
      Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
      const openPage = vi.fn();
      const device = 'https://auth.openai.com/codex/device';
      const browser = {
        start: vi.fn(async () => 'op-codex'),
        read: vi.fn(async (): Promise<BrowserSignInState> => ({
          state: 'open',
          url: device,
          userCode: 'ABCD-12345',
          needsCode: false,
        })),
        sendCode: vi.fn(async () => {}),
        openPage,
      };
      renderWith(
        <GiveMachineLogin
          {...form({
            provider: 'codex',
            providerName: 'Codex',
            kinds: [{ value: 'browser', label: 'Sign in with browser' }],
            browser,
          })}
        />
      );
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      const both = await screen.findByRole('link', { name: /Copy code & open sign-in page/ });
      expect(screen.getByText('Copy this code')).toBeInTheDocument();
      expect(screen.getByText('Sign in with ChatGPT and enter the code')).toBeInTheDocument();
      // The page waits for the person, so the code is seen first.
      await waitFor(() => expect(browser.read).toHaveBeenCalledTimes(2), { timeout: 4000 });
      expect(openPage).not.toHaveBeenCalled();

      await userEvent.click(both);
      expect(writeText).toHaveBeenCalledWith('ABCD-12345');
      await waitFor(() => expect(openPage).toHaveBeenCalledExactlyOnceWith(device));
      expect(await screen.findByText('Code copied')).toBeInTheDocument();
      expect(screen.getByText('Paste it on the sign-in page in your browser')).toBeInTheDocument();
      expect(screen.getByText('Waiting for you to finish signing in…')).toBeInTheDocument();

      // The address itself, for a browser elsewhere signed in to the account.
      expect(screen.getByText(device)).toBeInTheDocument();
      await userEvent.click(screen.getByRole('button', { name: 'Copy the sign-in link' }));
      expect(writeText).toHaveBeenLastCalledWith(device);
      writeText.mockClear();
      await waitFor(() =>
        expect(screen.getByRole('button', { name: 'Copy the sign-in link' })).toHaveTextContent(
          'Copied'
        )
      );

      // Opening it again does not copy again.
      await userEvent.click(screen.getByRole('link', { name: /Open the page again/ }));
      await waitFor(() => expect(openPage).toHaveBeenCalledTimes(2));
      expect(writeText).not.toHaveBeenCalled();
    });

    it('still opens the page where there is no clipboard to copy the code to', async () => {
      Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
      const openPage = vi.fn();
      const device = 'https://auth.openai.com/codex/device';
      const browser = {
        start: vi.fn(async () => 'op-codex'),
        read: vi.fn(async (): Promise<BrowserSignInState> => ({
          state: 'open',
          url: device,
          userCode: 'ABCD-12345',
          needsCode: false,
        })),
        sendCode: vi.fn(async () => {}),
        openPage,
      };
      renderWith(
        <GiveMachineLogin
          {...form({
            provider: 'codex',
            providerName: 'Codex',
            kinds: [{ value: 'browser', label: 'Sign in with browser' }],
            browser,
          })}
        />
      );
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      await userEvent.click(
        await screen.findByRole('link', { name: /Copy code & open sign-in page/ })
      );
      await waitFor(() => expect(openPage).toHaveBeenCalledExactlyOnceWith(device));
      // Nothing was copied, so it does not say so: the code stays on screen to type.
      expect(screen.queryByText('Code copied')).toBeNull();
      expect(
        screen.getByText('Enter the code above on the sign-in page in your browser')
      ).toBeInTheDocument();
      expect(screen.getByText('ABCD-12345')).toHaveClass('select-all');
      expect(screen.getByText('ABCD-12345')).toBeInTheDocument();
    });

    it('points a Claude sign-in to Vertex AI, one click away, where the machine takes it', async () => {
      const browser = {
        start: vi.fn(async () => 'op-browser'),
        read: vi.fn(),
        sendCode: vi.fn(),
        openPage: null,
      };
      const withVertex = [...browserKinds, { value: 'vertex' as const, label: 'Vertex AI' }];
      renderWith(<GiveMachineLogin {...form({ kinds: withVertex, browser })} />);
      expect(screen.getByText(/Claude then shows a code: paste it here/)).toBeInTheDocument();
      expect(
        screen.getByText(/Use Claude through Vertex AI or your company’s Google Cloud\?/)
      ).toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: 'Use Vertex AI instead' }));
      expect(screen.getByLabelText('Google Cloud project')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Use Vertex AI instead' })).toBeNull();
      expect(browser.start).not.toHaveBeenCalled();
      cleanup();

      renderWith(<GiveMachineLogin {...form({ kinds: browserKinds, browser })} />);
      expect(screen.queryByRole('button', { name: 'Use Vertex AI instead' })).toBeNull();
    });

    it('says why it could not be started', async () => {
      const browser = {
        start: vi.fn(async () => {
          throw new Error('This device has no key to keep a login with yet.');
        }),
        read: vi.fn(),
        openPage: null,
        sendCode: vi.fn(),
      };
      renderWith(<GiveMachineLogin {...form({ kinds: browserKinds, browser })} />);
      await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'The sign-in could not be started on laptop.'
      );
      expect(screen.getByRole('button', { name: 'Start again' })).toBeInTheDocument();
    });
  });
});
