import { setGrokBuildEnabled } from '@switch-console/shared';
import { describe, expect, it } from 'vitest';
import { CODEX_KEYRING_SIGN_IN_REQUIRED } from './codex/codex-adapter';
import { AI_PROVIDERS_LINK, providerName, startFailure } from './sign-in-guidance';

describe('providerName', () => {
  it('names the cursor provider Cursor, and Grok Build with grok_build on', () => {
    expect(providerName('cursor')).toBe('Cursor');
    setGrokBuildEnabled(true);
    try {
      expect(providerName('cursor')).toBe('Grok Build');
      expect(providerName('codex')).toBe('Codex');
    } finally {
      setGrokBuildEnabled(false);
    }
  });
});

const codex = { provider: 'codex', loginCommand: 'codex login' };

// What a Codex session that could not sign in failed with, as a room was told it.
const codexSignedOut = new Error(
  `[codex:223f8ad3] could not start a codex app-server thread: Error: ${CODEX_KEYRING_SIGN_IN_REQUIRED}\n` +
    '\u001b[2m2026-12-08T14:17:32Z\u001b[0m \u001b[31mERROR\u001b[0m codex_app_server: Codex could not find bubblewrap on PATH.'
);

describe('startFailure', () => {
  it('says where to sign in on a person’s computer, without the CLI’s advice or log', () => {
    const { message, signedOut } = startFailure(codexSignedOut, codex, false);
    expect(signedOut).toBe(true);
    expect(message).toBe(
      `Codex isn't signed in on the computer I run on. Sign it in from Settings → [AI providers](${AI_PROVIDERS_LINK}), or run \`codex login\` on that computer.`
    );
  });

  it('offers no command for Pi, whose own sign-in offers a Claude subscription', () => {
    const { message } = startFailure(
      new Error('Not signed in'),
      { provider: 'pi', loginCommand: null },
      false
    );
    expect(message).toBe(
      `Pi isn't signed in on the computer I run on. Sign it in from Settings → [AI providers](${AI_PROVIDERS_LINK}).`
    );
  });

  it('on Switch Cloud, never offers a command nobody can run there', () => {
    const { message } = startFailure(codexSignedOut, codex, true);
    expect(message).toBe(
      `Codex isn't signed in on Switch Cloud. Sign it in from Settings → [AI providers](${AI_PROVIDERS_LINK}).`
    );
  });

  it('keeps any other failure, only without terminal colour codes', () => {
    const failure = new Error('could not start: \u001b[31mENOSPC\u001b[0m no space left on device');
    expect(startFailure(failure, codex, false)).toEqual({
      message: 'could not start: ENOSPC no space left on device',
      signedOut: false,
    });
  });
});
