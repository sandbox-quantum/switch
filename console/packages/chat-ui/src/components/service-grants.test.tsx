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

describe('OnOffGrant, levels by the vendor’s labels', () => {
  it('reads the tools only when the list is opened, then shows each group', async () => {
    const read = vi.fn(async () => LEVELS);
    card(read);
    const toggle = screen.getByRole('button', { name: /Available tools/ });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(read).not.toHaveBeenCalled();

    await userEvent.click(toggle);

    expect(await screen.findByText('stripe_api_read')).toBeTruthy();
    expect(read).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Tools Stripe marks as read-only.')).toBeTruthy();
    expect(document.body.textContent).toContain(
      'Tool classifications follow Stripe-provided metadata'
    );
    expect(screen.getByText('Read and write adds')).toBeTruthy();
    expect(screen.getByText('Tools blocked by Switch.')).toBeTruthy();
    expect(screen.getByText('send_money').className).toContain('line-through');
    // At Read, what Read and write adds is shown as not offered.
    expect(screen.getByText('stripe_api_write').className).toContain('text-foreground-passive');
  });

  it('says so when the tools cannot be read', async () => {
    card(async () => {
      throw new Error('Switch could not read Stripe’s tools.');
    });
    await userEvent.click(screen.getByRole('button', { name: /Available tools/ }));
    expect((await screen.findByRole('alert')).textContent).toContain('could not read');
  });

  it('offers no list where the levels are Switch’s own, or nothing can read them', () => {
    card(async () => LEVELS, { ...STRIPE, levels_from_vendor: false });
    expect(screen.queryByRole('button', { name: /Available tools/ })).toBeNull();
    cleanup();
    card(null);
    expect(screen.queryByRole('button', { name: /Available tools/ })).toBeNull();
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
