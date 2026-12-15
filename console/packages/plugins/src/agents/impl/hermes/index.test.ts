import { describe, expect, it } from 'vitest';
import { plugin } from './index';

const dependency = plugin.capabilities.hostDependency;

describe('Hermes host dependency', () => {
  it('reads its version with `hermes acp --version`, which skips the update check', () => {
    expect(dependency.binaryNames).toEqual(['hermes']);
    expect(dependency.versionArgs).toEqual(['acp', '--version']);
  });

  it('points its version probe at Hermes’s own home, where it finds its environment', () => {
    expect(dependency.versionHomeEnv).toEqual({ HERMES_HOME: '.hermes' });
  });
});
