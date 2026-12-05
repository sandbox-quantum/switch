import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ProviderChoice } from '../model/buddy-setup';
import { BuddyProviderChoice } from './buddy-provider-choice';

afterEach(cleanup);

const CLAUDE: ProviderChoice = {
  id: 'claude',
  name: 'Claude Code',
  tag: 'Not signed in',
  tone: 'plain',
  disabled: false,
  logins: [
    { value: 'browser', label: 'Sign in with browser' },
    { value: 'api-key', label: 'API key' },
    { value: 'vertex', label: 'Vertex AI' },
  ],
  browserNote: null,
};
const CODEX: ProviderChoice = {
  ...CLAUDE,
  id: 'codex',
  name: 'Codex',
  tag: 'Signed in on Switch Cloud',
  tone: 'ready',
};
const PI: ProviderChoice = { ...CLAUDE, id: 'pi', name: 'Pi', tag: 'Coming soon', disabled: true };

function renderChoice(
  failure: { provider: string; reason: string } | null = null,
  alert: string | null = null
) {
  const onStart = vi.fn();
  const onUnusable = vi.fn();
  render(
    <BuddyProviderChoice
      lead="Your Switch Cloud starts with no AI logins. Pick one and sign in to it:"
      note={null}
      alert={alert}
      hint={<p>switch-buddy runs on your Switch Cloud.</p>}
      choices={[CLAUDE, CODEX, PI]}
      icon={(id) => <span data-icon={id} />}
      deviceName="Switch Cloud"
      thisComputer
      notes={{ browser: 'Runs once it is up.', sealed: 'Sealed here.' }}
      failure={failure}
      onPicked={() => {}}
      onStart={onStart}
      onUnusable={onUnusable}
    />
  );
  return { onStart, onUnusable };
}

function card(name: string): HTMLButtonElement {
  return screen.getByText(name).closest('button')!;
}

describe('BuddyProviderChoice', () => {
  it('shows every provider with where it stands, and the hint at the foot of the card', () => {
    renderChoice();
    const hint = screen.getByText('switch-buddy runs on your Switch Cloud.');
    const lead = screen.getByText(
      'Your Switch Cloud starts with no AI logins. Pick one and sign in to it:'
    );
    // The line over the cards first, the hint last, as on the dashboard.
    expect(lead.compareDocumentPosition(hint) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(hint.parentElement!.lastElementChild).toBe(hint);
    expect(card('Claude Code').textContent).toContain('Not signed in');
    expect(card('Codex').textContent).toContain('Signed in on Switch Cloud');
    expect(card('Pi').disabled).toBe(true);
  });

  it('starts with the sign-in the machine has for one signed in there', () => {
    const { onStart } = renderChoice();
    fireEvent.click(card('Codex'));
    expect(screen.getByText('Use the Codex sign-in it already has')).toBeTruthy();
    fireEvent.click(screen.getByText('Start with Codex'));
    expect(onStart).toHaveBeenCalledWith('codex', null);
  });

  it('asks for a login for one that needs it, alone above it, a browser sign-in first', () => {
    const { onStart } = renderChoice();
    fireEvent.click(card('Claude Code'));
    expect(screen.queryByText('Codex')).toBeNull();
    expect(screen.getByText('All providers')).toBeTruthy();
    expect(screen.getByText('Runs once it is up.')).toBeTruthy();
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onStart).toHaveBeenCalledWith('claude', 'browser');
  });

  it('hands back a key typed in as the login to hold, sending nothing itself', () => {
    const { onStart } = renderChoice();
    fireEvent.click(card('Claude Code'));
    fireEvent.click(screen.getByText('API key'));
    expect(screen.getByText('Sealed here.')).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText('API key'), {
      target: { value: '  sk-ant-test  ' },
    });
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onStart).toHaveBeenCalledWith('claude', {
      source: 'typed',
      kind: 'api-key',
      credential: 'sk-ant-test',
    });
  });

  it('says what is wrong with a Vertex AI key before anything is sent', () => {
    const { onStart, onUnusable } = renderChoice();
    fireEvent.click(card('Claude Code'));
    fireEvent.click(screen.getByText('Use Vertex AI instead'));
    fireEvent.change(screen.getByLabelText('Service account key'), { target: { value: 'nope' } });
    fireEvent.change(screen.getByLabelText('Google Cloud project'), {
      target: { value: 'my-gcp-project' },
    });
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onStart).not.toHaveBeenCalled();
    expect(onUnusable).toHaveBeenCalledWith('claude', 'vertex');
    expect(screen.getByRole('alert').textContent).toContain('The Google credential is not JSON.');
  });

  it('opens on the provider a login failed for, with why', () => {
    renderChoice({
      provider: 'claude',
      reason: 'The cloud box could not sign in with that login.',
    });
    expect(screen.getByText('All providers')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('could not sign in with that login');
  });

  it('says why the machine could not be had under the providers, which can still be picked', () => {
    renderChoice(null, 'Your cloud box did not start.');
    expect(screen.getByRole('alert').textContent).toBe('Your cloud box did not start.');
    expect(card('Claude Code').disabled).toBe(false);
  });
});
