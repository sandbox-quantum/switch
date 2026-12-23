import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ProviderChoice } from '../model/buddy-setup';
import { fixedVertexRegion, modelKeyOn, providerLoginKinds } from '../model/provider-catalogue';
import { registeredSupport } from '../model/registered-provider-support.testing';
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
  account: 'Claude',
  modelKey: null,
  vertexRegion: null,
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
  alert: string | null = null,
  choices: ProviderChoice[] = [CLAUDE, CODEX, PI],
  thisComputer = true
) {
  const onStart = vi.fn();
  const onUnusable = vi.fn();
  render(
    <BuddyProviderChoice
      note={null}
      alert={alert}
      hint={<p>switch-buddy runs on your Switch Cloud.</p>}
      choices={choices}
      icon={(id) => <span data-icon={id} />}
      deviceName="Switch Cloud"
      thisComputer={thisComputer}
      sealedNote="Sealed here."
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
    // No line over the cards on a cloud box, as on the dashboard; the hint last.
    expect(screen.queryByText(/starts with no AI logins/)).toBeNull();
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
    expect(screen.getByLabelText('Sign in with browser').getAttribute('aria-pressed')).toBe('true');
    // Only whose account it is, as the dashboard says it: nothing is sealed here for it.
    expect(screen.getByText('Sign in with your Claude account')).toBeTruthy();
    expect(screen.queryByText('Sealed here.')).toBeNull();
    expect(screen.queryByText('Use Vertex AI instead')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Sign in with Claude' }));
    expect(onStart).toHaveBeenCalledWith('claude', 'browser');
  });

  it.each([
    ['codex', 'Codex', 'ChatGPT'],
    ['opencode', 'OpenCode', 'ChatGPT'],
    ['cursor', 'Cursor', 'Cursor'],
    ['antigravity', 'Antigravity', 'Google'],
  ])(
    'names the account a browser sign-in to %s is with, on its button too',
    (id, name, account) => {
      const { onStart } = renderChoice(null, null, [{ ...CLAUDE, id, name, account }]);
      fireEvent.click(card(name));
      expect(screen.getByText(`Sign in with your ${account} account`)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: `Sign in with ${account}` }));
      expect(onStart).toHaveBeenCalledWith(id, 'browser');
    }
  );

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
    fireEvent.click(screen.getByText('Vertex AI'));
    fireEvent.change(screen.getByLabelText('Service account key'), { target: { value: 'nope' } });
    fireEvent.change(screen.getByLabelText('Google Cloud project'), {
      target: { value: 'my-gcp-project' },
    });
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onStart).not.toHaveBeenCalled();
    expect(onUnusable).toHaveBeenCalledWith('claude', 'vertex');
    expect(screen.getByRole('alert').textContent).toContain('The Google credential is not JSON.');
  });

  it('offers both Vertex AI logins, and reads the person’s own sign-in from this computer, saying what it gives', () => {
    const { onStart } = renderChoice(null, null, [
      { ...CLAUDE, logins: [{ value: 'vertex', label: 'Vertex AI' }] },
    ]);
    fireEvent.click(card('Claude Code'));
    expect(
      screen.getByLabelText('Service account key (recommended)').getAttribute('aria-pressed')
    ).toBe('true');
    expect(screen.queryByRole('note')).toBeNull();
    fireEvent.click(screen.getByLabelText('Your Google Cloud sign-in'));
    expect(screen.getByRole('note').textContent).toContain(
      'This gives the machine all of your Google Cloud access'
    );
    expect(screen.getByText(/made on this computer/)).toBeTruthy();
    expect(screen.queryByLabelText('Google sign-in')).toBeNull();
    fireEvent.change(screen.getByLabelText('Google Cloud project'), {
      target: { value: 'my-gcp-project' },
    });
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onStart).toHaveBeenCalledWith('claude', {
      source: 'vertex',
      project: 'my-gcp-project',
      region: 'global',
      credentials: { from: 'this-computer' },
    });
  });

  it('takes the person’s own sign-in in a browser as the file gcloud writes, and refuses a key given as one', () => {
    const signIn = JSON.stringify({
      type: 'authorized_user',
      client_id: 'a',
      client_secret: 'b',
      refresh_token: 'c',
    });
    const { onStart, onUnusable } = renderChoice(
      null,
      null,
      [{ ...CLAUDE, logins: [{ value: 'vertex', label: 'Vertex AI' }] }],
      false
    );
    fireEvent.click(card('Claude Code'));
    fireEvent.click(screen.getByLabelText('Your Google Cloud sign-in'));
    expect(screen.getByText(/application_default_credentials\.json/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Google Cloud project'), {
      target: { value: 'my-gcp-project' },
    });
    fireEvent.change(screen.getByLabelText('Google sign-in'), {
      target: {
        value: JSON.stringify({ type: 'service_account', client_email: 'a@b', private_key: 'x' }),
      },
    });
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onUnusable).toHaveBeenCalledWith('claude', 'vertex');
    expect(screen.getByRole('alert').textContent).toContain(
      'Choose Service account key to give it.'
    );

    fireEvent.change(screen.getByLabelText('Google sign-in'), { target: { value: signIn } });
    fireEvent.click(screen.getByText('Start with Claude Code'));
    expect(onStart).toHaveBeenCalledWith('claude', {
      source: 'vertex',
      project: 'my-gcp-project',
      region: 'global',
      credentials: { from: 'key', json: signIn },
    });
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

  it('holds Antigravity’s Vertex AI login on Switch Cloud to global, says why, and starts with it', async () => {
    const ANTIGRAVITY: ProviderChoice = {
      ...CLAUDE,
      id: 'antigravity',
      name: 'Antigravity',
      logins: [{ value: 'vertex', label: 'Vertex AI' }],
      account: 'Google',
      vertexRegion: fixedVertexRegion('antigravity', true),
    };
    const { onStart } = renderChoice(null, null, [ANTIGRAVITY]);
    fireEvent.click(card('Antigravity'));
    const region = screen.getByLabelText('Region') as HTMLInputElement;
    expect(region.value).toBe('global');
    expect(region.disabled).toBe(true);
    expect(screen.getByText(fixedVertexRegion('antigravity', true)!.why)).toBeTruthy();
    await userEvent.type(screen.getByLabelText('Google Cloud project'), 'my-project');
    fireEvent.change(screen.getByLabelText('Service account key'), {
      target: {
        value: JSON.stringify({
          type: 'service_account',
          client_email: 'a@b.iam.gserviceaccount.com',
          private_key: 'x',
        }),
      },
    });
    await userEvent.click(screen.getByRole('button', { name: 'Start with Antigravity' }));
    expect(onStart).toHaveBeenCalledWith(
      'antigravity',
      expect.objectContaining({ source: 'vertex', region: 'global' })
    );
  });

  it('lets Claude’s Vertex AI login name any region', async () => {
    renderChoice(null, null, [{ ...CLAUDE, logins: [{ value: 'vertex', label: 'Vertex AI' }] }]);
    fireEvent.click(card('Claude Code'));
    const region = screen.getByLabelText('Region') as HTMLInputElement;
    expect(region.disabled).toBe(false);
    await userEvent.clear(region);
    await userEvent.type(region, 'europe-west1');
    expect(region.value).toBe('europe-west1');
    expect(screen.queryByText(fixedVertexRegion('antigravity', true)!.why)).toBeNull();
  });

  it('gives Goose on Switch Cloud the model providers its gateway fronts, with its model, and nothing else', async () => {
    const goose = registeredSupport('goose');
    const GOOSE: ProviderChoice = {
      ...CLAUDE,
      id: 'goose',
      name: 'Goose',
      logins: providerLoginKinds(goose, true, true),
      modelKey: modelKeyOn(goose, true),
    };
    const { onStart } = renderChoice(null, null, [GOOSE]);
    fireEvent.click(card('Goose'));
    // A box takes only the model providers its gateway fronts, with no endpoint of one's own.
    expect(modelKeyOn(goose, true)?.providers).toEqual([
      'anthropic',
      'openai',
      'google',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ]);
    expect(screen.queryByLabelText('Endpoint')).toBeNull();
    await userEvent.type(screen.getByLabelText('API key', { selector: 'input' }), 'sk-test');
    const start = screen.getByRole('button', { name: 'Start with Goose' });
    expect(start).toBeDisabled();
    await userEvent.type(screen.getByLabelText('Model'), 'claude-sonnet-5');
    await userEvent.click(start);
    expect(onStart).toHaveBeenCalledWith('goose', {
      source: 'model-key',
      provider: 'anthropic',
      key: 'sk-test',
      model: 'claude-sonnet-5',
      baseUrl: '',
      region: '',
      project: '',
    });
  });
});
