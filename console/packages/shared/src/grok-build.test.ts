import { afterEach, describe, expect, it } from 'vitest';
import {
  GROK_BUILD_ENV,
  GROK_BUILD_FLAG,
  grokBuildEnabled,
  setGrokBuildEnabled,
} from './grok-build';

describe('grok build', () => {
  afterEach(() => {
    delete process.env[GROK_BUILD_ENV];
  });

  it('is the grok_build flag, off until set', () => {
    expect(GROK_BUILD_FLAG).toBe('grok_build');
    expect(grokBuildEnabled()).toBe(false);
  });

  it('is kept in the environment, for the processes this one starts', () => {
    expect(setGrokBuildEnabled(true)).toBe(true);
    expect(grokBuildEnabled()).toBe(true);
    expect(process.env[GROK_BUILD_ENV]).toBe('1');
    expect(setGrokBuildEnabled(true)).toBe(false);
    expect(setGrokBuildEnabled(false)).toBe(true);
    expect(grokBuildEnabled()).toBe(false);
    expect(process.env[GROK_BUILD_ENV]).toBeUndefined();
    expect(setGrokBuildEnabled(false)).toBe(false);
  });

  it('reads only 1 as on', () => {
    process.env[GROK_BUILD_ENV] = 'true';
    expect(grokBuildEnabled()).toBe(false);
  });
});
