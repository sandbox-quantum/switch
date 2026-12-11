import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import {
  isOpenCodeKey,
  OPENCODE_CONSOLE_URL,
  OPENCODE_KEYS_DOC_URL,
  OpenCodeKeySteps,
} from './opencode-key-steps';

afterEach(cleanup);

describe('OpenCodeKeySteps', () => {
  it('links to where the key is made and walks to a personal API key', () => {
    render(<OpenCodeKeySteps />);
    const open = screen.getByRole('link', { name: /OpenCode console/ });
    expect(open).toHaveAttribute('href', OPENCODE_CONSOLE_URL);
    expect(open).toHaveAttribute('target', '_blank');
    expect(screen.getByRole('link', { name: 'About OpenCode API keys' })).toHaveAttribute(
      'href',
      OPENCODE_KEYS_DOC_URL
    );
    // Account sits under Settings, in its Personal section.
    const path = screen.getByText('Personal API keys').closest('li')!;
    expect(path.textContent).toMatch(/^Settings\s*Account\s*Personal API keys\s*Add API key/);
    expect(screen.getByText(/only shown once/)).toBeInTheDocument();
  });

  it('stands in only for OpenCode’s API key', () => {
    expect(isOpenCodeKey('opencode', 'api-key')).toBe(true);
    expect(isOpenCodeKey('opencode', 'auth-json')).toBe(false);
    expect(isOpenCodeKey('codex', 'api-key')).toBe(false);
  });
});
