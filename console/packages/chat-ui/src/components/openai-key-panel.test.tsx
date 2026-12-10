import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { looksLikeOpenAiKey, tidyOpenAiKey } from '../model/openai-key';
import { OpenAiKeyPanel, RemoveOpenAiKeyDialog } from './openai-key-panel';

afterEach(cleanup);

describe('the OpenAI key shape', () => {
  it('takes a key with the spaces and line breaks a paste brings removed', () => {
    expect(tidyOpenAiKey('  sk-proj-abc\n def ')).toBe('sk-proj-abcdef');
  });

  it.each(['sk-proj-abcdefgh1234', 'sk-abcdefgh_-12', 'sk-svcacct-ABCDEFGH'])(
    'accepts %s',
    (key) => {
      expect(looksLikeOpenAiKey(key)).toBe(true);
    }
  );

  it.each(['', 'sk-', 'sk-short', 'pk-abcdefghijk', 'sk-ant-api03-…', 'abc sk-abcdefghij'])(
    'refuses %j',
    (key) => {
      expect(looksLikeOpenAiKey(key)).toBe(false);
    }
  );
});

describe('OpenAiKeyPanel', () => {
  function renderPanel(connect = vi.fn(), mode: 'add' | 'replace' = 'add') {
    const onConnected = vi.fn();
    const onCancel = vi.fn();
    render(
      <OpenAiKeyPanel mode={mode} connect={connect} onConnected={onConnected} onCancel={onCancel} />
    );
    return {
      connect,
      onConnected,
      onCancel,
      field: screen.getByLabelText('OpenAI API key') as HTMLInputElement,
    };
  }

  it('is hidden by default, with nothing remembered, spellchecked or filled in for it', () => {
    const { field } = renderPanel();
    expect(field.type).toBe('password');
    expect(field.getAttribute('autocomplete')).toBe('off');
    expect(field.getAttribute('spellcheck')).toBe('false');
    expect(field.getAttribute('autocapitalize')).toBe('off');
    expect(
      (screen.getByRole('button', { name: 'Connect Codex' }) as HTMLButtonElement).disabled
    ).toBe(true);
    fireEvent.change(field, { target: { value: '   ' } });
    expect(
      (screen.getByRole('button', { name: 'Connect Codex' }) as HTMLButtonElement).disabled
    ).toBe(true);
  });

  it('is hidden again when it opens again after being shown', () => {
    const { field } = renderPanel();
    fireEvent.change(field, { target: { value: 'sk-test-key-0001' } });
    fireEvent.click(screen.getByRole('button', { name: 'Show key' }));
    expect(field.type).toBe('text');
    cleanup();
    const again = renderPanel();
    expect(again.field.type).toBe('password');
    expect(again.field.value).toBe('');
  });

  it('cancel clears the field and closes', () => {
    const { field, onCancel } = renderPanel();
    fireEvent.change(field, { target: { value: 'sk-test-key-0001' } });
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(field.value).toBe('');
    expect(onCancel).toHaveBeenCalled();
  });

  it('connects a tidied key, and closes once it works', async () => {
    const connect = vi.fn().mockResolvedValue('ok');
    const { field, onConnected } = renderPanel(connect);
    fireEvent.change(field, { target: { value: ' sk-test-key-0001\n' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect Codex' }));
    await waitFor(() => expect(onConnected).toHaveBeenCalled());
    expect(connect).toHaveBeenCalledWith('sk-test-key-0001');
    expect(field.value).toBe('');
  });

  it('never repeats the key in what it shows, whatever the outcome', async () => {
    for (const outcome of ['rejected', 'unreachable'] as const) {
      let finish: (value: string) => void = () => {};
      const connect = vi.fn(() => new Promise((resolve) => (finish = resolve)));
      const { field } = renderPanel(connect as never);
      fireEvent.change(field, { target: { value: 'sk-KEYMARKER-0001' } });
      fireEvent.click(screen.getByRole('button', { name: 'Connect Codex' }));
      expect(field.value).toBe('');
      expect(field.disabled).toBe(true);
      await act(async () => finish(outcome));
      await screen.findByRole('button', { name: 'Connect Codex' });
      expect(document.body.innerHTML).not.toContain('KEYMARKER');
      cleanup();
    }
  });

  it('a connect that throws reads as not checked', async () => {
    const connect = vi.fn().mockRejectedValue(new Error('sk-KEYMARKER-0001 failed'));
    const { field } = renderPanel(connect);
    fireEvent.change(field, { target: { value: 'sk-KEYMARKER-0001' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect Codex' }));
    expect(
      await screen.findByText(
        'We couldn’t check the key just now. Try again in a moment. The key wasn’t saved.'
      )
    ).toBeTruthy();
    expect(document.body.innerHTML).not.toContain('KEYMARKER');
  });

  it('says when there have been too many tries, and that a rejected key must be pasted again', async () => {
    for (const [outcome, words] of [
      ['rate-limited', 'Too many tries for now. Wait a few minutes, then try again.'],
      [
        'rejected',
        'OpenAI didn’t accept that key. Paste it again, and check it’s copied in full and still active.',
      ],
    ] as const) {
      const { field } = renderPanel(vi.fn().mockResolvedValue(outcome));
      fireEvent.change(field, { target: { value: 'sk-test-key-0001' } });
      fireEvent.click(screen.getByRole('button', { name: 'Connect Codex' }));
      expect(await screen.findByText(words)).toBeTruthy();
      expect(field.value).toBe('');
      await waitFor(() => expect(document.activeElement).toBe(field));
      cleanup();
    }
  });

  it('replaces under its own title and button', () => {
    renderPanel(vi.fn(), 'replace');
    expect(screen.getByText('Replace Codex’s login with an API key')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Save new key' })).toBeTruthy();
  });
});

describe('RemoveOpenAiKeyDialog', () => {
  it('removes only once confirmed, and says so when it could not', async () => {
    const remove = vi.fn().mockRejectedValueOnce(new Error('no')).mockResolvedValueOnce(undefined);
    const onClose = vi.fn();
    render(<RemoveOpenAiKeyDialog open remove={remove} onClose={onClose} />);
    expect(screen.getByText('Remove Codex’s login?')).toBeTruthy();
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Remove login' }));
    expect(
      await screen.findByText('We couldn’t remove the login just now. Try again in a moment.')
    ).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Remove login' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });
});
