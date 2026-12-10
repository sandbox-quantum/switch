import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { LicenseAcceptance, LicenseText } from '../contracts/onboarding';
import { pendingAcceptKey } from '../model/first-run';
import { LicenseStep } from './license-step';

const LICENSE: LicenseText = { version: 'v2', text: 'Software: Agent Switch\nThe terms.' };
const ACCEPTED: LicenseAcceptance = { version: 'v2', accepted_version: 'v2', accepted_at: 'now' };

function telemetry() {
  return { pageShown: vi.fn(), done: vi.fn(), failed: vi.fn(), refused: vi.fn() };
}

function renderStep({
  readLicense = vi.fn(async () => LICENSE),
  acceptLicense = vi.fn(async (_version: string) => ACCEPTED),
  showSteps = false,
} = {}) {
  const onAccepted = vi.fn();
  const reports = telemetry();
  const view = render(
    <LicenseStep
      showSteps={showSteps}
      userId="u1"
      readLicense={readLicense}
      acceptLicense={acceptLicense}
      onAccepted={onAccepted}
      telemetry={reports}
    />
  );
  return { ...view, readLicense, acceptLicense, onAccepted, reports };
}

async function acceptButton(): Promise<HTMLButtonElement> {
  const button = screen.getByRole<HTMLButtonElement>('button', {
    name: 'I have reviewed and accept the license',
  });
  await waitFor(() => expect(button).toBeEnabled());
  return button;
}

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
});

describe('LicenseStep', () => {
  it('shows the license it reads, and accepts the version shown', async () => {
    const { readLicense, acceptLicense, onAccepted, reports } = renderStep();
    expect(await screen.findByText(/The terms\./)).toBeInTheDocument();
    expect(readLicense).toHaveBeenCalledTimes(1);
    expect(reports.pageShown).toHaveBeenCalledWith('license');

    fireEvent.click(await acceptButton());

    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith(ACCEPTED));
    expect(acceptLicense).toHaveBeenCalledWith('v2');
    expect(reports.done).toHaveBeenCalledWith('license_accepted');
    expect(window.sessionStorage.getItem(pendingAcceptKey('u1'))).toBeNull();
  });

  it('reports the step opened once, however often it renders', async () => {
    const { reports, rerender, readLicense, acceptLicense, onAccepted } = renderStep();
    await screen.findByText(/The terms\./);
    rerender(
      <LicenseStep
        showSteps={false}
        userId="u1"
        readLicense={readLicense}
        acceptLicense={acceptLicense}
        onAccepted={onAccepted}
        telemetry={{ ...reports }}
      />
    );
    expect(reports.pageShown).toHaveBeenCalledTimes(1);
    expect(readLicense).toHaveBeenCalledTimes(1);
  });

  it('marks itself as sign-up’s license step when asked to', async () => {
    renderStep({ showSteps: true });
    expect(screen.getByText('License').closest('li')).toHaveAttribute('aria-current', 'step');
    await screen.findByText(/The terms\./);
  });

  it('says why a press could not be recorded, and lets the person press again', async () => {
    const acceptLicense = vi
      .fn<(version: string) => Promise<LicenseAcceptance>>()
      .mockRejectedValueOnce(new Error('Not signed in'))
      .mockResolvedValueOnce(ACCEPTED);
    const { onAccepted, reports } = renderStep({ acceptLicense });
    await screen.findByText(/The terms\./);

    fireEvent.click(await acceptButton());

    expect(
      await screen.findByText(
        "Couldn't record that you accepted the license (Not signed in). Press accept again to try once more."
      )
    ).toBeInTheDocument();
    expect(reports.failed).toHaveBeenCalledWith('license_accepted', expect.any(Error));
    expect(onAccepted).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(pendingAcceptKey('u1'))).toBeNull();

    fireEvent.click(await acceptButton());
    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith(ACCEPTED));
  });

  it('offers nothing to accept when the license cannot be read', async () => {
    renderStep({ readLicense: vi.fn(async () => Promise.reject(new Error('Unreadable'))) });
    expect(await screen.findByText("Couldn't load the license: Unreadable")).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'I have reviewed and accept the license' })
    ).toBeDisabled();
  });

  it('never resends a press the page did not see answered: it asks for another', async () => {
    window.sessionStorage.setItem(pendingAcceptKey('u1'), 'v2');
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { acceptLicense } = renderStep();

    expect(
      await screen.findByText('We didn’t get your acceptance, please press Accept again.')
    ).toBeInTheDocument();
    expect(acceptLicense).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(pendingAcceptKey('u1'))).toBeNull();
    const logged = warn.mock.calls.map((call) => JSON.stringify(call)).join('\n');
    expect(logged).toContain('License accept pending when the license page loaded again');
    expect(logged).not.toContain('u1');
    warn.mockRestore();
  });
});
