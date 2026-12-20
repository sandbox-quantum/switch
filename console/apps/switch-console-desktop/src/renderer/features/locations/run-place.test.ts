import { describe, expect, it } from 'vitest';
import { defaultRunPlace } from './run-place';

describe('defaultRunPlace', () => {
  it('starts where a provider is ready: this computer when one is signed in here, else the cloud box', () => {
    expect(defaultRunPlace(true)).toBe('local');
    expect(defaultRunPlace(false)).toBe('cloud');
    expect(defaultRunPlace(null)).toBeNull();
  });
});
