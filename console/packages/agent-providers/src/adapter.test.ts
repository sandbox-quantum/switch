import { describe, expect, it } from 'vitest';
import { ProviderSessionError, ProviderUnavailableError, withoutProviderTag } from './adapter';

describe('withoutProviderTag', () => {
  it('drops the session tag a provider error carries', () => {
    const error = new ProviderSessionError(
      'pi',
      'eb24c1d0-1111-4222-8333-944455556666',
      'Could not start Pi: Model not found: google/nope'
    );
    expect(withoutProviderTag(error.message)).toBe(
      'Could not start Pi: Model not found: google/nope'
    );
  });

  it('drops a provider-only tag', () => {
    expect(
      withoutProviderTag(new ProviderUnavailableError('codex', 'Not signed in.').message)
    ).toBe('Not signed in.');
  });

  it('drops a quoted provider error, its class and tag, inside the message', () => {
    expect(
      withoutProviderTag(
        '[junie:734fd58c-1111-4222-8333-944455556666] Could not start Junie: ProviderSessionError: [junie:734fd58c-1111-4222-8333-944455556666] Unavailable model: eu.anthropic.claude-sonnet-5-5'
      )
    ).toBe('Could not start Junie: Unavailable model: eu.anthropic.claude-sonnet-5-5');
  });

  it('leaves a message without a tag, or with brackets later on, as it is', () => {
    expect(withoutProviderTag('Run claude auth login [now].')).toBe('Run claude auth login [now].');
  });
});
