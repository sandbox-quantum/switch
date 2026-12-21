import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { MachineLoginInput } from '../contracts/machine-logins';
import { GiveMachineLogin, type OperationOutcome } from './give-machine-login';

afterEach(cleanup);

function renderForm(provider: string) {
  const give = vi.fn(async (_login: MachineLoginInput) => 'op-1');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <GiveMachineLogin
        machineName="Switch Cloud"
        provider={provider}
        providerName={provider === 'junie' ? 'Junie' : 'Droid'}
        account=""
        kinds={[{ value: 'api-key', label: 'API key' }]}
        modelKey={null}
        thisComputer={false}
        browser={null}
        browserNote={null}
        queryKey={['test']}
        give={give}
        outcome={async (): Promise<OperationOutcome> => ({ state: 'pending' })}
        withdraw={async () => {}}
        failureText={(_error, fallback) => fallback}
        sealing={null}
        onClose={() => {}}
      />
    </QueryClientProvider>
  );
  return give;
}

const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label, { selector: 'input' }), { target: { value } });

describe("Junie's API key form", () => {
  it('gives a JetBrains service account as the login, once its client ID and secret are in', async () => {
    const give = renderForm('junie');
    await userEvent.click(screen.getByRole('button', { name: 'JetBrains service account' }));
    expect(screen.queryByLabelText('API key', { selector: 'input' })).toBeNull();
    const signIn = screen.getByRole('button', { name: 'Sign in' });
    type('Client ID', 'client-id');
    expect(signIn).toBeDisabled();
    type('Client secret', 'client-secret');
    type('Workspace ID', 'ws-1');
    expect(signIn).toBeEnabled();
    await userEvent.click(signIn);
    expect(give).toHaveBeenCalledWith({
      source: 'typed',
      kind: 'api-key',
      credential: JSON.stringify({
        v: 1,
        service_account: { id: 'client-id', secret: 'client-secret', workspace: 'ws-1' },
      }),
    });
  });

  it('still takes a Junie API key as it is', async () => {
    const give = renderForm('junie');
    type('API key', 'junie-key');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(give).toHaveBeenCalledWith({
      source: 'typed',
      kind: 'api-key',
      credential: 'junie-key',
    });
  });

  it('offers no service account to another provider', () => {
    renderForm('droid');
    expect(screen.queryByRole('button', { name: 'JetBrains service account' })).toBeNull();
  });
});
