import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { GrantableService, ServiceGrant, ToolLevels } from '../contracts/service-grants';
import { OnOffGrant } from './service-grants';

const STRIPE: GrantableService = {
  slug: 'stripe',
  name: 'Stripe',
  description: 'Payments.',
  enabled: true,
  connectable: true,
  status: 'connected',
  unavailable_reason: null,
  read_only_reason: null,
  pass_through: true,
  grant_levels: true,
  levels_from_vendor: true,
  token_lifetime: 3600,
  key: null,
  workspace_enabled: null,
  custom: null,
  replaced_by: [],
  consent: null,
  connect_levels: [],
};

const READ: ServiceGrant = {
  service: 'stripe',
  name: 'Stripe',
  access: 'read',
  resources: {},
  summary: 'helper reads Stripe as you.',
};

const LEVELS: ToolLevels = {
  read: ['stripe_api_read', 'stripe_search'],
  write: ['stripe_api_write'],
  destructive: ['delete_customer'],
  never: ['send_money'],
};

function card(
  readToolLevels: (() => Promise<ToolLevels>) | null,
  service: GrantableService = STRIPE
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <OnOffGrant
        service={service}
        grant={READ}
        agentName="helper"
        busy={false}
        onTurnOn={() => {}}
        onTurnOff={() => {}}
        readToolLevels={readToolLevels}
      />
    </QueryClientProvider>
  );
}

afterEach(cleanup);

describe('OnOffGrant, stacked permission ladder (Concept A)', () => {
  it('keeps tool lists collapsed in per-tier dropdowns until expanded and dims Write & Destructive at Read', async () => {
    const read = vi.fn(async () => LEVELS);
    const onTurnOn = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={READ}
          agentName="helper"
          busy={false}
          hideTitle
          onTurnOn={onTurnOn}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          readToolLevels={read}
        />
      </QueryClientProvider>
    );

    const readTrigger = await screen.findByRole('button', { name: /View 2 read tools/i });
    expect(read).toHaveBeenCalledTimes(1);
    expect(screen.getByText('View and search without making changes.')).toBeTruthy();
    // Tools are hidden until the tier dropdown is expanded
    expect(screen.queryByText('stripe_api_read')).toBeNull();
    expect(screen.queryByText('stripe_api_write')).toBeNull();

    await userEvent.click(readTrigger);
    expect(screen.getByText('stripe_api_read')).toBeTruthy();

    // Expanding Write dropdown inspects dimmed Write tools without toggling Write on
    await userEvent.click(screen.getByRole('button', { name: /View 1 write tool/i }));
    expect(onTurnOn).not.toHaveBeenCalled();
    expect(screen.getByText('stripe_api_write').className).toContain('text-foreground-passive');
    expect(screen.getByText('Requires Write above.')).toBeTruthy();

    // Restricted (`never`) tools stay collapsed until clicked
    expect(screen.queryByText('send_money')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: /restricted tool/i }));
    expect(screen.getByText('send_money').className).toContain('line-through');

    // Toggling Write switches access to write
    await userEvent.click(screen.getByRole('switch', { name: 'Write access for Stripe' }));
    expect(onTurnOn).toHaveBeenCalledWith('write');
  });

  it('shows a filter input when an expanded tier has more than 15 tools', async () => {
    const manyRead = Array.from({ length: 18 }, (_, i) => `tool_${i + 1}`);
    const read = vi.fn(async () => ({ ...LEVELS, read: manyRead }));
    card(read);

    await userEvent.click(await screen.findByRole('button', { name: /View 18 read tools/i }));
    const filter = screen.getByRole('searchbox', { name: /Filter read tools/i });
    await userEvent.type(filter, 'tool_18');
    expect(screen.getByText('tool_18')).toBeTruthy();
    expect(screen.queryByText('tool_1')).toBeNull();
  });

  it('says so when the tools cannot be read and offers retry and connector link', async () => {
    const onReconnect = vi.fn();
    const read = vi.fn(async () => {
      throw new Error('Switch could not read Stripe’s tools.');
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={READ}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onReconnect={onReconnect}
          readToolLevels={read}
        />
      </QueryClientProvider>
    );
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('could not read');
    expect(screen.queryByText(/0 tools/i)).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: /Try again/i }));
    expect(read).toHaveBeenCalledTimes(2);

    await userEvent.click(screen.getByRole('button', { name: /Open Stripe/i }));
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it('shows a Reconnect card with direct link and hides empty tiers when status is needs_reauthorization', async () => {
    const onReconnect = vi.fn();
    const read = vi.fn(async () => LEVELS);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={{ ...STRIPE, status: 'needs_reauthorization' }}
          grant={READ}
          agentName="helper"
          busy={false}
          hideTitle
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          onReconnect={onReconnect}
          readToolLevels={read}
        />
      </QueryClientProvider>
    );

    expect(screen.getByText('Reconnect needed')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('Your Stripe sign-in expired.');
    expect(read).not.toHaveBeenCalled();
    expect(screen.queryByText('Read')).toBeNull();
    expect(screen.queryByText(/0 tools/i)).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: /Reconnect Stripe/i }));
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it('switches to the Reconnect card when reading tools fails with connector_revoked', async () => {
    const onReconnect = vi.fn();
    const onReconnectNeeded = vi.fn();
    const read = vi.fn(async () => {
      throw Object.assign(new Error('Stripe rejected your sign-in. Reconnect Stripe.'), {
        code: 'connector_revoked',
      });
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={READ}
          agentName="helper"
          busy={false}
          hideTitle
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          onReconnect={onReconnect}
          onReconnectNeeded={onReconnectNeeded}
          readToolLevels={read}
        />
      </QueryClientProvider>
    );

    const btn = await screen.findByRole('button', { name: /Reconnect Stripe/i });
    expect(screen.getByText('Reconnect needed')).toBeTruthy();
    expect(screen.queryByText('View and search without making changes.')).toBeNull();
    expect(screen.queryByText(/0 tools/i)).toBeNull();
    expect(onReconnectNeeded).toHaveBeenCalledTimes(1);

    await userEvent.click(btn);
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it('shows the Reconnect card and disables turning on when a grant mutation reports reconnectRequired', async () => {
    const onReconnect = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={null}
          agentName="helper"
          busy={false}
          hideTitle
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          onReconnect={onReconnect}
          reconnectRequired
          readToolLevels={async () => LEVELS}
        />
      </QueryClientProvider>
    );

    expect(screen.getByText('Reconnect needed')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain(
      'Reconnect before turning it on for helper.'
    );
    expect(
      screen.getByRole('switch', { name: 'Stripe for helper' }).getAttribute('aria-disabled')
    ).toBe('true');
    await userEvent.click(screen.getByRole('button', { name: /Reconnect Stripe/i }));
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it('renders simple Read / Read and write segmented control where levels are not vendor-labeled', () => {
    card(async () => LEVELS, { ...STRIPE, levels_from_vendor: false });
    expect(screen.getByRole('button', { name: 'Read and write' })).toBeTruthy();
    expect(screen.queryByRole('switch', { name: 'Write access for Stripe' })).toBeNull();
  });

  it('requires a second confirmation listing destructive tools before saving Allow', async () => {
    const onSetDestructive = vi.fn();
    const read = vi.fn(async () => LEVELS);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={{ ...READ, access: 'write', destructive_mode: 'off' }}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={onSetDestructive}
          readToolLevels={read}
        />
      </QueryClientProvider>
    );

    expect(await screen.findByRole('button', { name: /View 1 destructive tool/i })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Ask me' })).toBeNull();
    expect(
      screen.getByText('Off — turn on to allow deletes and irreversible changes.')
    ).toBeTruthy();
    const toggle = screen.getByRole('switch', { name: 'Destructive access for Stripe' });
    await userEvent.click(toggle);
    expect(onSetDestructive).not.toHaveBeenCalled();

    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('Allow 1 destructive tool?');
    // Tool list stays collapsed in the dropdown rather than duplicating inside the dialog
    expect(screen.queryByText('delete_customer')).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: /Allow 1 tool/ }));
    expect(onSetDestructive).toHaveBeenCalledWith('allow', ['delete_customer']);
  });

  it('disables the Destructive switch when a connector reports no destructive tools', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={{ ...READ, access: 'write', destructive_mode: 'off' }}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          readToolLevels={async () => ({ ...LEVELS, destructive: [] })}
        />
      </QueryClientProvider>
    );

    expect(await screen.findByText('No destructive tools reported.')).toBeTruthy();
    expect(
      screen
        .getByRole('switch', { name: 'Destructive access for Stripe' })
        .getAttribute('aria-disabled')
    ).toBe('true');
  });

  it('surfaces newly-added destructive tools with grouped dropdown and inline Review & allow confirmation', async () => {
    const onSetDestructive = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={{
            ...READ,
            access: 'write',
            destructive_mode: 'allow',
            allowed_destructive_tools: ['delete_customer', 'stale_removed_tool'],
          }}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={onSetDestructive}
          readToolLevels={async () => ({
            ...LEVELS,
            destructive: ['delete_customer', 'purge_account', 'wipe_invoice'],
          })}
        />
      </QueryClientProvider>
    );

    expect(await screen.findByText('Read, Write & 1 destructive (2 new blocked)')).toBeTruthy();
    expect(screen.getByText('2 new blocked')).toBeTruthy();
    expect(
      screen.getByText('Allowed for 1 confirmed tool. 2 new tools stay blocked.')
    ).toBeTruthy();

    // Expanding dropdown groups New — blocked above Allowed
    await userEvent.click(
      screen.getByRole('button', { name: /View 3 destructive tools \(2 blocked\)/i })
    );
    expect(screen.getByText('New — blocked (2)')).toBeTruthy();
    expect(screen.getByText('Allowed (1)')).toBeTruthy();
    expect(screen.getByText('purge_account')).toBeTruthy();
    expect(screen.getByText('delete_customer')).toBeTruthy();

    // Review shows the <=8 new tools inline; Keep blocked cancels without saving
    await userEvent.click(screen.getByRole('button', { name: 'Review' }));
    const dialog = await screen.findByRole('alertdialog', {
      name: /Confirm allowing new destructive Stripe tools/i,
    });
    expect(dialog.textContent).toContain('Allow 2 new destructive tools?');
    expect(dialog.textContent).toContain('purge_account');
    expect(dialog.textContent).toContain('wipe_invoice');

    await userEvent.click(screen.getByRole('button', { name: 'Keep blocked' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(onSetDestructive).not.toHaveBeenCalled();

    // Re-open Review and confirm: saves live destructive tools (pruning stale removed tools)
    await userEvent.click(screen.getByRole('button', { name: 'Review' }));
    await userEvent.click(screen.getByRole('button', { name: 'Allow 2 new' }));
    expect(onSetDestructive).toHaveBeenCalledWith('allow', [
      'delete_customer',
      'purge_account',
      'wipe_invoice',
    ]);
  });

  it('keeps >8 newly-added destructive tools collapsed to the searchable grouped dropdown', async () => {
    const allowed = Array.from({ length: 10 }, (_, i) => `old_delete_${i + 1}`);
    const added = Array.from({ length: 10 }, (_, i) => `new_purge_${i + 1}`);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={{
            ...READ,
            access: 'write',
            destructive_mode: 'allow',
            allowed_destructive_tools: allowed,
          }}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          readToolLevels={async () => ({ ...LEVELS, destructive: [...allowed, ...added] })}
        />
      </QueryClientProvider>
    );

    await userEvent.click(await screen.findByRole('button', { name: 'Review' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('Allow 10 new destructive tools?');
    expect(dialog.textContent).toContain('Inspect the full list in the dropdown below.');
    expect(screen.queryByText('new_purge_1')).toBeNull();

    await userEvent.click(
      screen.getByRole('button', { name: /View 20 destructive tools \(10 blocked\)/i })
    );
    const filter = screen.getByRole('searchbox', { name: /Filter destructive tools/i });
    await userEvent.type(filter, 'new_purge_10');
    expect(screen.getByText('New — blocked (1)')).toBeTruthy();
    expect(screen.getByText('new_purge_10')).toBeTruthy();
    expect(screen.queryByText(/Allowed \(/)).toBeNull();
  });

  it('hides the review strip and blocked group when all destructive tools are already confirmed', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <OnOffGrant
          service={STRIPE}
          grant={{
            ...READ,
            access: 'write',
            destructive_mode: 'allow',
            allowed_destructive_tools: ['delete_customer'],
          }}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={() => {}}
          readToolLevels={async () => LEVELS}
        />
      </QueryClientProvider>
    );

    await userEvent.click(await screen.findByRole('button', { name: 'View 1 destructive tool' }));
    expect(screen.getByText('Read, Write & 1 destructive allowed')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Review' })).toBeNull();
    expect(screen.queryByText(/new blocked/i)).toBeNull();
    expect(screen.queryByText(/New — blocked/)).toBeNull();
    expect(screen.getByText('delete_customer')).toBeTruthy();
  });
});

describe('OnOffGrant, its badge', () => {
  it('names the level a Google product grant reaches, as its card does', () => {
    const docs: GrantableService = {
      ...STRIPE,
      slug: 'google-docs',
      name: 'Google Docs',
      grant_levels: false,
      levels_from_vendor: false,
      consent: 'read',
    };
    card(null, docs);
    expect(screen.getByText('Read')).toBeTruthy();
    expect(screen.queryByText('On')).toBeNull();
    cleanup();
    card(null, { ...docs, consent: null });
    expect(screen.getByText('On')).toBeTruthy();
  });
});
