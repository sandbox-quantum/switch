import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConnectorIcon } from '../contracts/connectors';
import type { CustomConnectorChecks, CustomTestResult } from '../model/custom-connectors';
import { Dialog, DialogContent } from '../primitives/dialog';
import {
  AddCustomConnectorForm,
  CustomConnectorTools,
  EditCustomConnectorForm,
} from './custom-connector-form';

const Icon: ConnectorIcon = ({ iconUrl }) => <span data-icon={iconUrl ?? ''} />;

const CUSTOM = {
  audience: 'personal' as const,
  added_by: { id: 'u2', name: 'Grace' },
  added_at: '2026-12-01T10:00:00Z',
  url: 'https://mcp.acme.example/mcp',
  header_name: null,
  header_prefix: null,
  icon_data_url: null,
  can_edit: true,
  can_change_audience: false,
};

function checksWith(overrides: Partial<CustomConnectorChecks> = {}): CustomConnectorChecks {
  return {
    inspect: vi.fn(async (url: string) => ({
      url,
      suggested_name: '',
      auth_type: null,
      suggested_description: null,
      icon_data_url: null,
    })),
    test: vi.fn(async () => ({ tools: [], sign_in_ready: null })),
    icon: vi.fn(async () => null),
    ...overrides,
  };
}

function renderAdd(props: {
  checks: CustomConnectorChecks;
  admin: boolean;
  onAdd?: Parameters<typeof AddCustomConnectorForm>[0]['onAdd'];
}) {
  return render(
    <Dialog open>
      <DialogContent>
        <AddCustomConnectorForm
          Icon={Icon}
          checks={props.checks}
          admin={props.admin}
          workspaceName="Acme"
          onAdd={props.onAdd ?? (async () => {})}
          onClose={() => {}}
          onBusyChange={() => {}}
        />
      </DialogContent>
    </Dialog>
  );
}

async function checkAddress(user: ReturnType<typeof userEvent.setup>, url: string) {
  await user.type(screen.getByLabelText('Connector URL'), url);
  await user.click(screen.getByRole('button', { name: 'Check connector' }));
  await screen.findByLabelText('Name');
}

async function pickCategory(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(screen.getByRole('combobox', { name: 'Category' }));
  await user.click(await screen.findByRole('option', { name }));
}

describe('adding a custom connector', () => {
  afterEach(() => cleanup());

  it('starts with only the address and the check', async () => {
    const user = userEvent.setup();
    renderAdd({ checks: checksWith(), admin: true });
    const check = screen.getByRole('button', { name: 'Check connector' }) as HTMLButtonElement;
    expect(check.disabled).toBe(true);
    expect(screen.queryByLabelText('Name')).toBeNull();
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByRole('button', { name: 'More info (optional)' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Test connector' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add connector' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
    await user.type(screen.getByLabelText('Connector URL'), 'https://mcp.acme.example/mcp');
    expect(check.disabled).toBe(false);
  });

  it('shows the form after a check, and hides it again when the address changes', async () => {
    const user = userEvent.setup();
    renderAdd({ checks: checksWith(), admin: true });
    await checkAddress(user, 'https://mcp.acme.example/mcp');
    expect(screen.getByRole('radio', { name: 'Everyone in Acme' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'More info (optional)' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Test connector' })).toBeTruthy();

    await user.type(screen.getByLabelText('Connector URL'), '/x');
    expect(screen.queryByLabelText('Name')).toBeNull();
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Test connector' })).toBeNull();
  });

  it('shows only the error when the check fails', async () => {
    const user = userEvent.setup();
    const checks = checksWith({
      inspect: vi.fn(async () => {
        throw new Error('No connector answers at this address (HTTP 404). Check the address.');
      }),
    });
    renderAdd({ checks, admin: true });
    await user.type(screen.getByLabelText('Connector URL'), 'https://example.com/nothing');
    await user.click(screen.getByRole('button', { name: 'Check connector' }));
    expect(
      await screen.findByText('No connector answers at this address (HTTP 404). Check the address.')
    ).toBeTruthy();
    expect(screen.queryByLabelText('Name')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Test connector' })).toBeNull();
  });

  it('adds a server that takes a key only once its test passed, with what the server says of itself', async () => {
    const user = userEvent.setup();
    const checks = checksWith({
      inspect: vi.fn(async () => ({
        url: 'https://mcp.acme.example/mcp',
        suggested_name: 'Acme CRM',
        auth_type: null,
        suggested_description: 'Accounts and deals.',
        icon_data_url: 'data:image/png;base64,AAAA',
      })),
      test: vi.fn(async () => ({
        tools: [{ name: 'update_deal', description: '', changes_data: true }],
        sign_in_ready: null,
      })),
    });
    const onAdd = vi.fn(async () => {});
    renderAdd({ checks, admin: false, onAdd });

    await checkAddress(user, 'https://mcp.acme.example/mcp');
    expect(screen.getByText(/likely takes an API key/)).toBeTruthy();
    expect((screen.getByLabelText('Name') as HTMLInputElement).value).toBe('Acme CRM');
    expect(
      screen.getByText('Only workspace admins can share a connector with everyone.')
    ).toBeTruthy();

    await user.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-test');
    expect(screen.queryByLabelText('Description')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'More info (optional)' }));
    expect((screen.getByLabelText('Description') as HTMLInputElement).value).toBe(
      'Accounts and deals.'
    );

    expect(screen.queryByRole('button', { name: 'Add connector' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Test connector' }));
    expect(
      await screen.findByText(/Connector works\. 1 tools\. 1 tool changes data\./)
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Test connector' })).toBeNull();

    const key = screen.getByLabelText('API key', { selector: 'input' });
    await user.type(key, '2');
    expect(screen.getByRole('button', { name: 'Test connector' })).toBeTruthy();
    await user.type(key, '{Backspace}');
    await user.click(screen.getByRole('button', { name: 'Test connector' }));

    await user.click(await screen.findByRole('button', { name: 'Add connector' }));
    await waitFor(() =>
      expect(onAdd).toHaveBeenCalledWith({
        url: 'https://mcp.acme.example/mcp',
        auth_type: 'api_key',
        header_name: 'Authorization',
        header_prefix: 'Bearer ',
        api_key: 'sk-test',
        name: 'Acme CRM',
        description: 'Accounts and deals.',
        category: null,
        links: null,
        icon_data_url: 'data:image/png;base64,AAAA',
        audience: 'personal',
      })
    );
  });

  it('swaps Test connector for Add connector after a pass, and back when the address changes', async () => {
    const user = userEvent.setup();
    renderAdd({ checks: checksWith(), admin: false });
    await checkAddress(user, 'https://mcp.acme.example/mcp');
    await user.click(screen.getByRole('button', { name: 'None' }));
    expect(screen.queryByRole('button', { name: 'Add connector' })).toBeNull();

    await user.click(screen.getByRole('button', { name: 'Test connector' }));
    expect(await screen.findByRole('button', { name: 'Add connector' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Test connector' })).toBeNull();

    await user.type(screen.getByLabelText('Connector URL'), '/x');
    await user.click(screen.getByRole('button', { name: 'Check connector' }));
    await user.click(await screen.findByRole('button', { name: 'None' }));
    expect(screen.getByRole('button', { name: 'Test connector' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Add connector' })).toBeNull();
  });

  it('drops a check result that comes back after the address changed', async () => {
    const user = userEvent.setup();
    let release: () => void = () => {};
    const inspect = checksWith().inspect;
    const checks = checksWith({
      inspect: vi.fn(
        (url: string) =>
          new Promise<Awaited<ReturnType<CustomConnectorChecks['inspect']>>>((resolve) => {
            release = () => void inspect(url).then(resolve);
          })
      ),
    });
    renderAdd({ checks, admin: false });
    const url = screen.getByLabelText('Connector URL');
    await user.type(url, 'https://mcp.acme.example/mcp');
    await user.click(screen.getByRole('button', { name: 'Check connector' }));
    await user.clear(url);
    await user.type(url, 'https://mcp.other.example/mcp');
    release();

    await waitFor(() => expect(checks.inspect).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByLabelText('Name')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Test connector' })).toBeNull();
  });

  it('drops a test result that comes back after the address changed', async () => {
    const user = userEvent.setup();
    let release: (result: CustomTestResult) => void = () => {};
    const checks = checksWith({
      test: vi.fn(
        () =>
          new Promise<CustomTestResult>((resolve) => {
            release = resolve;
          })
      ),
    });
    renderAdd({ checks, admin: false });
    await checkAddress(user, 'https://mcp.acme.example/mcp');
    await user.click(screen.getByRole('button', { name: 'None' }));

    await user.click(screen.getByRole('button', { name: 'Test connector' }));
    const url = screen.getByLabelText('Connector URL');
    await user.clear(url);
    await user.type(url, 'https://mcp.other.example/mcp');
    release({ tools: [], sign_in_ready: null });
    await user.click(screen.getByRole('button', { name: 'Check connector' }));
    await user.click(await screen.findByRole('button', { name: 'None' }));

    await waitFor(() =>
      expect(
        (screen.getByRole('button', { name: 'Test connector' }) as HTMLButtonElement).disabled
      ).toBe(false)
    );
    expect(screen.queryByText(/Connector works/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add connector' })).toBeNull();
  });

  it('shows what adding it threw, and lets an admin share it with the workspace', async () => {
    const user = userEvent.setup();
    const onAdd = vi.fn(async () => {
      throw new Error('That address is already added.');
    });
    renderAdd({ checks: checksWith(), admin: true, onAdd });
    await checkAddress(user, 'https://mcp.acme.example/mcp');
    await user.click(screen.getByRole('button', { name: 'None' }));
    await user.click(screen.getByRole('radio', { name: 'Everyone in Acme' }));
    await user.click(screen.getByRole('button', { name: 'More info (optional)' }));
    await user.type(screen.getByLabelText('Description'), 'Public tools.');
    await pickCategory(user, 'Data');
    await user.click(screen.getByRole('button', { name: 'Test connector' }));
    await user.click(await screen.findByRole('button', { name: 'Add connector' }));

    expect(await screen.findByText('That address is already added.')).toBeTruthy();
    expect(onAdd).toHaveBeenCalledWith(
      expect.objectContaining({
        audience: 'workspace',
        description: 'Public tools.',
        category: 'Data',
      })
    );
  });

  it('refuses an icon that is too big, before anything is sent', async () => {
    renderAdd({ checks: checksWith(), admin: true });
    await checkAddress(userEvent.setup(), 'https://mcp.acme.example/mcp');
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const big = new File([new Uint8Array(64 * 1024 + 1)], 'icon.png', { type: 'image/png' });
    await userEvent.upload(input, big);
    expect((await screen.findByRole('alert')).textContent).toBe(
      'That image is 65 KB. Use one of 64 KB or less.'
    );
  });
});

describe('editing a custom connector', () => {
  afterEach(() => cleanup());

  it('saves what reads, and leaves the audience to an admin', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn(async () => {});
    render(
      <Dialog open>
        <DialogContent>
          <EditCustomConnectorForm
            Icon={Icon}
            connector={{
              slug: 'custom-0a1b2c3d',
              name: 'Acme CRM',
              description: 'Accounts and deals.',
              category: 'CRM',
              links: null,
              auth_type: 'none',
              custom: CUSTOM,
            }}
            workspaceName="Acme"
            siteIcon={async () => null}
            onSave={onSave}
            onClose={() => {}}
            onBusyChange={() => {}}
          />
        </DialogContent>
      </Dialog>
    );
    expect(screen.getByText('Only you')).toBeTruthy();
    expect(screen.queryByRole('radio')).toBeNull();
    const name = screen.getByLabelText('Name');
    await user.clear(name);
    await user.type(name, 'Acme');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith({
        name: 'Acme',
        description: 'Accounts and deals.',
        category: 'CRM',
        links: null,
        icon_data_url: null,
      })
    );
  });
});

describe("a custom connector's tools", () => {
  afterEach(() => cleanup());

  it('lists them once connected, marking the ones that change data', async () => {
    const listTools = vi.fn(async () => [
      { name: 'search', description: '', changes_data: false },
      { name: 'update_deal', description: '', changes_data: true },
    ]);
    const { rerender } = render(
      <CustomConnectorTools slug="custom-1" name="Acme" connected={false} listTools={listTools} />
    );
    expect(screen.getByText('Connect Acme to see its tools.')).toBeTruthy();
    expect(listTools).not.toHaveBeenCalled();
    rerender(<CustomConnectorTools slug="custom-1" name="Acme" connected listTools={listTools} />);
    expect(await screen.findByText('update_deal')).toBeTruthy();
    expect(screen.getByText('1 tool changes data. They are marked.')).toBeTruthy();
    expect(listTools).toHaveBeenCalledWith('custom-1');
  });
});
