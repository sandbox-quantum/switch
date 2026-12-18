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

  it('leaves a message without a tag, or with brackets later on, as it is', () => {
    expect(withoutProviderTag('Run claude auth login [now].')).toBe('Run claude auth login [now].');
  });
});
