import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { BoxLoginCandidate, BoxModelLogin } from '../model/box-model-logins';
import type { ModelProvider } from '../model/model-key-login';
import { noProviderSupport, type ProviderSupport } from '../model/provider-catalogue';
import { BoxModelLoginsSection, GiveBoxModelLogin } from './box-model-logins';
import type { OperationOutcome } from './give-machine-login';
import type { MachineProvidersAccess } from './machine-providers';

afterEach(cleanup);

function onCloud(id: string, modelProviders: ModelProvider[]): ProviderSupport {
  return {
    ...noProviderSupport(id),
    cloud: { login: 'gateway', browserSignIn: false, loginKinds: ['model-key'], modelProviders },
  };
}

const candidates: BoxLoginCandidate[] = [
  { id: 'claude', name: 'Claude Code', support: onCloud('claude', ['anthropic']), ownLogin: false },
  {
    id: 'goose',
    name: 'Goose',
    support: onCloud('goose', ['anthropic', 'amazon-bedrock']),
    ownLogin: false,
  },
  { id: 'pi', name: 'Pi', support: onCloud('pi', ['anthropic']), ownLogin: true },
];

const anthropic: BoxModelLogin = {
  modelProvider: 'anthropic',
  revision: 2,
  updatedAt: '2026-12-01T10:00:00Z',
};
const bedrock: BoxModelLogin = { modelProvider: 'amazon-bedrock', revision: 1, updatedAt: null };

function withQueries(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

function section(
  logins: BoxModelLogin[] | undefined,
  remove = vi.fn(async () => {}),
  {
    modelProviders = ['anthropic', 'amazon-bedrock'] as ModelProvider[],
    access = { kind: 'online' } as MachineProvidersAccess,
    acceptsLogins = true,
    sent = vi.fn(),
  } = {}
) {
  withQueries(
    <BoxModelLoginsSection
      machineName="Switch Cloud"
      logins={logins}
      error={null}
      candidates={candidates}
      modelProviders={modelProviders}
      access={access}
      acceptsLogins={acceptsLogins}
      queryKey={['test']}
      addForm={(onClose, ready) => (
        <>
          <button type="button" onClick={onClose}>
            the add form
          </button>
          <button
            type="button"
            onClick={() =>
              ready().then(
                () => sent('sent'),
                (error: Error) => sent(error.message)
              )
            }
          >
            send the login
          </button>
        </>
      )}
      remove={remove}
      failureText={(_error, fallback) => fallback}
    />
  );
  return remove;
}

describe('the Model logins section of a Switch Cloud box', () => {
  it('says when the box has none yet, and opens the add form', async () => {
    section([]);
    expect(screen.getByText('No model login yet.')).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: 'Add a model login' }));
    expect(screen.getByRole('button', { name: 'the add form' })).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: 'the add form' }));
    expect(screen.queryByRole('button', { name: 'the add form' })).toBeNull();
  });

  it('offers no add form while no model provider is known, nor where the box takes no login', () => {
    section([], undefined, { modelProviders: [] });
    expect(screen.queryByRole('button', { name: 'Add a model login' })).toBeNull();
    cleanup();
    section([], undefined, { acceptsLogins: false });
    expect(screen.queryByRole('button', { name: 'Add a model login' })).toBeNull();
    cleanup();
    section([], undefined, { access: { kind: 'offline' } });
    expect(screen.queryByRole('button', { name: 'Add a model login' })).toBeNull();
  });

  it('says why a box that cannot be reached takes no login', async () => {
    section([], undefined, {
      access: { kind: 'blocked', reason: 'an administrator stopped it.' },
    });
    await userEvent.click(screen.getByRole('button', { name: 'Add a model login' }));
    const dialog = await screen.findByRole('dialog');
    expect(
      within(dialog).getByText(
        "Switch can't give Switch Cloud a model login: an administrator stopped it."
      )
    ).toBeVisible();
    expect(screen.queryByRole('button', { name: 'the add form' })).toBeNull();
  });

  it('starts Switch Cloud its owner stopped before the login is sent, after asking', async () => {
    const start = vi.fn(async () => {});
    const sent = vi.fn();
    section([], undefined, { access: { kind: 'start', start }, sent });
    await userEvent.click(screen.getByRole('button', { name: 'Add a model login' }));
    await userEvent.click(screen.getByRole('button', { name: 'send the login' }));
    let dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Start Switch Cloud?')).toBeVisible();
    expect(sent).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() =>
      expect(sent).toHaveBeenCalledWith('Switch Cloud was not started, so nothing was sent.')
    );
    expect(start).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'send the login' }));
    dialog = await screen.findByRole('dialog');
    await userEvent.click(within(dialog).getByRole('button', { name: 'Start and add' }));
    await waitFor(() => expect(sent).toHaveBeenLastCalledWith('sent'));
    expect(start).toHaveBeenCalledOnce();
  });

  it('lists each model login with its revision', () => {
    section([anthropic, bedrock]);
    const items = within(screen.getByRole('list')).getAllByRole('listitem');
    expect(items.map((item) => item.textContent)).toEqual([
      expect.stringMatching(/^AnthropicRevision 2 · updated .+ agoRemove$/),
      'Amazon BedrockRevision 1Remove',
    ]);
  });

  it('removes one only once confirmed, naming the providers it signs out', async () => {
    const remove = section([anthropic, bedrock]);
    await userEvent.click(
      screen.getByRole('button', { name: 'Remove the Anthropic model login from Switch Cloud' })
    );
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Remove Switch Cloud’s Anthropic login?')).toBeVisible();
    expect(
      within(dialog).getByText(
        /This signs out Claude Code on Switch Cloud: .* Goose moves to the box's Amazon Bedrock login\./
      )
    ).toBeVisible();
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove login' }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith('anthropic'));
  });
});

describe('the box model login form', () => {
  it('says there is nothing to give a login for, rather than failing, with no model provider', () => {
    withQueries(
      <GiveBoxModelLogin
        machineName="Switch Cloud"
        modelProviders={[]}
        note={null}
        queryKey={['test']}
        give={vi.fn()}
        outcome={async (): Promise<OperationOutcome> => ({ state: 'succeeded' })}
        withdraw={vi.fn(async () => {})}
        failureText={(_error, fallback) => fallback}
        sealing={null}
        onClose={() => {}}
      />
    );
    expect(screen.getByText('No provider on Switch Cloud takes a model login.')).toBeVisible();
  });

  it('gives a model provider key under the model provider it is for', async () => {
    const give = vi.fn(async () => 'op-1');
    withQueries(
      <GiveBoxModelLogin
        machineName="Switch Cloud"
        modelProviders={['anthropic', 'amazon-bedrock']}
        note={null}
        queryKey={['test']}
        give={give}
        outcome={async (): Promise<OperationOutcome> => ({ state: 'succeeded' })}
        withdraw={vi.fn(async () => {})}
        failureText={(_error, fallback) => fallback}
        sealing={null}
        onClose={() => {}}
      />
    );
    expect(screen.getByText('Add a model login')).toBeVisible();
    expect(screen.getByText(/Give Switch Cloud a model provider’s key once/)).toBeVisible();
    expect(screen.queryByLabelText('Endpoint')).toBeNull();
    await userEvent.click(screen.getByRole('combobox', { name: 'Model provider' }));
    await userEvent.click(await screen.findByRole('option', { name: 'Amazon Bedrock' }));
    fireEvent.change(screen.getByLabelText('API key', { selector: 'input' }), {
      target: { value: 'test-key' },
    });
    fireEvent.change(screen.getByLabelText('AWS region'), { target: { value: 'eu-central-1' } });
    const signIn = screen.getByRole('button', { name: 'Sign in' });
    // Every provider that uses it starts on its model.
    expect(signIn).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Model'), {
      target: { value: 'eu.anthropic.claude-sonnet-5' },
    });
    await userEvent.click(signIn);
    expect(give).toHaveBeenCalledWith({
      source: 'model-key',
      provider: 'amazon-bedrock',
      key: 'test-key',
      model: 'eu.anthropic.claude-sonnet-5',
      baseUrl: '',
      region: 'eu-central-1',
      project: '',
    });
    expect(
      await screen.findByText(
        'Switch Cloud has the login. Providers there without a login of their own use it.'
      )
    ).toBeVisible();
  });

  it('takes back a model login the box refused, under the model provider it was for', async () => {
    const withdraw = vi.fn(async (_provider: ModelProvider) => {});
    withQueries(
      <GiveBoxModelLogin
        machineName="Switch Cloud"
        modelProviders={['anthropic', 'amazon-bedrock']}
        note={null}
        queryKey={['test']}
        give={vi.fn(async () => 'op-1')}
        outcome={async (): Promise<OperationOutcome> => ({
          state: 'failed',
          code: 'login_rejected',
          message: "Anthropic didn't accept this key.",
        })}
        withdraw={withdraw}
        failureText={(_error, fallback) => fallback}
        sealing={null}
        onClose={() => {}}
      />
    );
    fireEvent.change(screen.getByLabelText('API key', { selector: 'input' }), {
      target: { value: 'test-key' },
    });
    fireEvent.change(screen.getByLabelText('Model'), { target: { value: 'claude-sonnet-5' } });
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(
      await screen.findByText('Switch did not keep this login on Switch Cloud.')
    ).toBeVisible();
    expect(withdraw).toHaveBeenCalledTimes(1);
    expect(withdraw).toHaveBeenCalledWith('anthropic');
  });
});
