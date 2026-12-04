import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { OrganizationSetupForm } from './organization-setup-form';

function telemetry() {
  return { pageShown: vi.fn(), done: vi.fn(), failed: vi.fn(), refused: vi.fn() };
}

function renderForm({
  createOrganization = vi.fn(async (_name: string) => {}),
  needsSignInAgain = vi.fn((_error: unknown) => false),
  onSignInAgain = vi.fn((): Promise<boolean> | void => {}),
} = {}) {
  const onCreated = vi.fn();
  const reports = telemetry();
  render(
    <OrganizationSetupForm
      createOrganization={createOrganization}
      onCreated={onCreated}
      needsSignInAgain={needsSignInAgain}
      onSignInAgain={onSignInAgain}
      telemetry={reports}
    />
  );
  return { createOrganization, onCreated, onSignInAgain, reports };
}

const field = () => screen.getByLabelText('Organization name');
const create = () => screen.getByRole('button', { name: 'Create organization' });

afterEach(cleanup);

describe('OrganizationSetupForm', () => {
  it('says nothing is wrong until a name is typed, and then what is', () => {
    renderForm();
    expect(screen.getByText('You can change it later.')).toBeInTheDocument();
    expect(create()).toBeDisabled();

    fireEvent.change(field(), { target: { value: 'Acme "Labs"' } });
    expect(screen.getByText('A name can\'t contain " or \\.')).toBeInTheDocument();
    expect(field()).toHaveAttribute('aria-invalid', 'true');
    expect(create()).toBeDisabled();

    fireEvent.change(field(), { target: { value: 'Acme\u200B' } });
    expect(screen.getByText("A name can't contain invisible characters.")).toBeInTheDocument();

    fireEvent.change(field(), { target: { value: 'Acme Labs' } });
    expect(screen.getByText('You can change it later.')).toBeInTheDocument();
    expect(create()).toBeEnabled();
  });

  it('creates the organization by its name composed and trimmed, then goes on', async () => {
    const { createOrganization, onCreated, reports } = renderForm();
    fireEvent.change(field(), { target: { value: '  Cafe\u0301  ' } });
    fireEvent.click(create());

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(createOrganization).toHaveBeenCalledWith('Café');
    expect(reports.done).toHaveBeenCalledWith('workspace_created');
  });

  it('says it can take a while as it waits', async () => {
    renderForm({ createOrganization: vi.fn(() => new Promise<void>(() => {})) });
    fireEvent.change(field(), { target: { value: 'Acme' } });
    fireEvent.click(create());
    expect(
      await screen.findByText('Setting up your organization. This can take up to a minute.')
    ).toBeInTheDocument();
    expect(field()).toBeDisabled();
  });

  it('shows the refusal, and offers a fresh sign-in when the refusal asks for one', async () => {
    const refusal = new Error('Your sign-in has ended. Sign in again to create an organization.');
    const { onCreated, onSignInAgain, reports } = renderForm({
      createOrganization: vi.fn(async () => Promise.reject(refusal)),
      needsSignInAgain: vi.fn((error: unknown) => error === refusal),
    });
    fireEvent.change(field(), { target: { value: 'Acme' } });
    fireEvent.click(create());

    expect(await screen.findByText(refusal.message)).toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
    expect(reports.failed).toHaveBeenCalledWith('workspace_created', refusal);
    expect(create()).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'Sign in again' }));
    expect(onSignInAgain).toHaveBeenCalledTimes(1);
  });

  it('offers no sign-in for any other refusal', async () => {
    renderForm({ createOrganization: vi.fn(async () => Promise.reject(new Error('Refused.'))) });
    fireEvent.change(field(), { target: { value: 'Acme' } });
    fireEvent.click(create());
    expect(await screen.findByText('Refused.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Sign in again' })).toBeNull();
  });

  it('creates it again under the same name once the app has signed the person in again', async () => {
    const refusal = new Error('Sign in again to create an organization.');
    const createOrganization = vi
      .fn(async (_name: string) => {})
      .mockRejectedValueOnce(refusal)
      .mockResolvedValueOnce(undefined);
    const { onCreated } = renderForm({
      createOrganization,
      needsSignInAgain: vi.fn((error: unknown) => error === refusal),
      onSignInAgain: vi.fn(async () => true),
    });
    fireEvent.change(field(), { target: { value: 'Acme' } });
    fireEvent.click(create());
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in again' }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(createOrganization).toHaveBeenCalledTimes(2);
    expect(createOrganization).toHaveBeenLastCalledWith('Acme');
    expect(screen.queryByText(refusal.message)).toBeNull();
  });

  it('keeps the refusal on screen when the sign-in did not happen', async () => {
    const refusal = new Error('Sign in again to create an organization.');
    const createOrganization = vi.fn(async (_name: string) => Promise.reject(refusal));
    const onSignInAgain = vi.fn(async () => false);
    renderForm({
      createOrganization,
      needsSignInAgain: vi.fn((error: unknown) => error === refusal),
      onSignInAgain,
    });
    fireEvent.change(field(), { target: { value: 'Acme' } });
    fireEvent.click(create());
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in again' }));

    await waitFor(() => expect(onSignInAgain).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Sign in again' })).toBeEnabled()
    );
    expect(createOrganization).toHaveBeenCalledTimes(1);
    expect(screen.getByText(refusal.message)).toBeInTheDocument();
  });
});
