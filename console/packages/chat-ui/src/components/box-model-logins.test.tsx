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

function section(logins: BoxModelLogin[] | undefined, remove = vi.fn(async () => {})) {
  withQueries(
    <BoxModelLoginsSection
      machineName="Switch Cloud"
      logins={logins}
      error={null}
      candidates={candidates}
      queryKey={['test']}
      addForm={(onClose) => (
        <button type="button" onClick={onClose}>
          the add form
        </button>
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
  it('gives a model provider key under the model provider it is for', async () => {
    const give = vi.fn(async () => 'op-1');
    withQueries(
      <GiveBoxModelLogin
        machineName="Switch Cloud"
        modelProviders={['anthropic', 'amazon-bedrock']}
        queryKey={['test']}
        give={give}
        outcome={async (): Promise<OperationOutcome> => ({ state: 'succeeded' })}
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
});
