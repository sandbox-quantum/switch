import { describe, expect, it } from 'vitest';
import { CLINE_VERSION, plugin } from './index';

const dependency = plugin.capabilities.hostDependency;

describe('Cline host dependency', () => {
  it('reads its version with its own updating and telemetry off, so the probe makes no request', () => {
    expect(dependency.binaryNames).toEqual(['cline']);
    expect(dependency.versionArgs ?? ['--version']).toEqual(['--version']);
    expect(dependency.versionEnv).toEqual({
      CLINE_NO_AUTO_UPDATE: '1',
      CLINE_TELEMETRY_DISABLED: '1',
    });
  });

  it('installs the tested 3.x release', () => {
    const options = dependency.installCommands.macos ?? [];
    expect(options.find((option) => option.recommended)?.command).toContain(
      `cline@${CLINE_VERSION}`
    );
  });
});
