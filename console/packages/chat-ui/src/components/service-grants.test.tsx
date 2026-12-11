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
  it('loads tool tiers inline inside Read, Write, and Destructive cards and grays out Write & Destructive at Read', async () => {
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

    expect(await screen.findByText('stripe_api_read')).toBeTruthy();
    expect(read).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Tools Stripe marks as read-only.')).toBeTruthy();
    // Write tool is shown dimmed at Read; Destructive requires Write
    expect(screen.getByText('stripe_api_write').className).toContain('text-foreground-passive');
    expect(screen.getByText('Requires Write access above.')).toBeTruthy();
    // Restricted (`never`) tools stay collapsed until clicked
    expect(screen.queryByText('send_money')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: /restricted tool/i }));
    expect(screen.getByText('send_money').className).toContain('line-through');

    // Toggling Write switches access to write
    await userEvent.click(screen.getByRole('switch', { name: 'Write access for Stripe' }));
    expect(onTurnOn).toHaveBeenCalledWith('write');
  });

  it('says so when the tools cannot be read', async () => {
    card(async () => {
      throw new Error('Switch could not read Stripe’s tools.');
    });
    expect((await screen.findByRole('alert')).textContent).toContain('could not read');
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
          grant={{ ...READ, access: 'write', destructive_mode: 'ask' }}
          agentName="helper"
          busy={false}
          onTurnOn={() => {}}
          onTurnOff={() => {}}
          onSetDestructive={onSetDestructive}
          readToolLevels={read}
        />
      </QueryClientProvider>
    );

    expect(await screen.findByText('delete_customer')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Allow' }));
    expect(onSetDestructive).not.toHaveBeenCalled();

    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('delete_customer');

    await userEvent.click(screen.getByRole('button', { name: /Allow 1 tool/ }));
    expect(onSetDestructive).toHaveBeenCalledWith('allow', ['delete_customer']);
  });
});
