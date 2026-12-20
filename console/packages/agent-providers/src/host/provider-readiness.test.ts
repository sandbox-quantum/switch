import { chmod, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, describe, expect, it } from 'vitest';
import { CLAUDE_TOO_OLD, parseClaudeAuthStatus, parseClaudeTestReply } from '../claude/sign-in';
import { aboutFailure, parseCursorAbout, parseGrokModels } from '../cursor/cursor-adapter';
import { checkProviderReadiness } from './provider-readiness';

describe('a Cursor API key', () => {
  it('is taken as given: Cursor cannot check one without spending a request', async () => {
    expect(
      await checkProviderReadiness({
        provider: 'cursor',
        binaryPath: '/nonexistent/cursor-agent',
        cwd: '/',
        env: { CURSOR_API_KEY: 'crsr_synthetic' },
      })
    ).toEqual({
      status: 'authenticated',
      message: 'Signs in with the Cursor API key it was given.',
      models: [],
    });
  });
});

describe.skipIf(process.platform === 'win32')('a sign-in check', () => {
  it('runs the CLI with its own updating turned off', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'readiness-self-update-'));
    try {
      // Passes `droid doctor`'s auth check only when the check turned updates off.
      const droid = join(dir, 'droid');
      await writeFile(
        droid,
        [
          '#!/bin/sh',
          'if [ "$FACTORY_DROID_AUTO_UPDATE_ENABLED" = false ]; then status=pass; else status=fail; fi',
          'printf \'{"results":[{"id":"auth.verify","status":"%s"}]}\\n\' "$status"',
        ].join('\n')
      );
      await chmod(droid, 0o755);
      const readiness = await checkProviderReadiness({
        provider: 'droid',
        binaryPath: droid,
        cwd: dir,
        env: { PATH: process.env.PATH ?? '' },
      });
      expect(readiness.status).toBe('authenticated');
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe('provider authentication', () => {
  it('recognizes signed-out Claude without assuming an installed CLI is ready', () => {
    expect(parseClaudeAuthStatus('{"loggedIn":false}').status).toBe('unauthenticated');
  });
  it('says an old Claude Code cannot report its sign-in, instead of failing the check', () => {
    expect(parseClaudeAuthStatus('Usage: claude [options] [command] [prompt]')).toEqual({
      status: 'unknown',
      message: CLAUDE_TOO_OLD,
      models: [],
    });
  });
  it('takes a test prompt that answered as signed in', () => {
    expect(parseClaudeTestReply('{"type":"result","is_error":false,"result":"OK"}').status).toBe(
      'authenticated'
    );
  });
  it('takes a test prompt that failed as not signed in, with what Claude said', () => {
    const answer = parseClaudeTestReply(
      '{"type":"result","is_error":true,"result":"Invalid API key · Fix external API key"}'
    );
    expect(answer.status).toBe('unauthenticated');
    expect(answer.message).toContain('Invalid API key');
  });
  it('reads what went wrong from `errors` when the result does not say', () => {
    const answer = parseClaudeTestReply(
      '{"type":"result","subtype":"error_during_execution","is_error":true,"errors":["API Error: 401 OAuth token has expired"]}'
    );
    expect(answer.status).toBe('unauthenticated');
    expect(answer.message).toContain('OAuth token has expired');
  });
  it('shows a failure Claude only wrote to stderr, without calling it too old', () => {
    const answer = parseClaudeTestReply('', 'Error: Could not load credentials from keychain\n');
    expect(answer).toEqual({
      status: 'unknown',
      message:
        'Claude Code could not answer a test prompt ("Error: Could not load credentials from keychain").',
      models: [],
    });
  });
  it('takes a test prompt with options Claude does not know as Claude being too old', () => {
    expect(
      parseClaudeTestReply('', "error: unknown option '--no-session-persistence'").message
    ).toBe(CLAUDE_TOO_OLD);
    expect(parseClaudeTestReply('', '').message).toBe(CLAUDE_TOO_OLD);
  });
  it('accepts native API-key authentication', () => {
    expect(parseClaudeAuthStatus('{"loggedIn":true,"authMethod":"api-key"}').status).toBe(
      'authenticated'
    );
  });
  it('does not return account details to the renderer', () => {
    expect(parseCursorAbout('User Email: user@example.com')).toEqual({
      status: 'authenticated',
      message: 'Signed in.',
      models: [],
    });
  });
  it('accepts Cursor table output without a colon', () => {
    expect(parseCursorAbout('User Email          user@example.com').status).toBe('authenticated');
  });
  it('recognizes signed-out Cursor', () => {
    expect(parseCursorAbout('User Email: Not logged in').status).toBe('unauthenticated');
  });
  it('keeps an unsupported status command inconclusive', () => {
    expect(parseCursorAbout('Unknown command about').status).toBe('unknown');
  });
  it('does not turn a missing executable into a signed-out result', async () => {
    expect(
      (
        await checkProviderReadiness({
          provider: 'claude',
          binaryPath: '/nonexistent/provider',
          cwd: process.cwd(),
          env: {},
        })
      ).status
    ).toBe('unknown');
  });
});

it.each(['Not logged in. Run agent login.', 'Authentication required', 'Not signed in'])(
  'recognizes signed-out Cursor without an account row: %s',
  (output) => {
    expect(parseCursorAbout(output).status).toBe('unauthenticated');
  }
);

describe("Cursor's check when agent about gives no answer", () => {
  it('says it was ended for taking too long, not that the setup is wrong', () => {
    expect(aboutFailure(Object.assign(new Error('Command failed'), { killed: true }))).toBe(
      "Cursor's agent about did not answer within 15 seconds, so its sign-in could not be checked. Check that this machine reaches Cursor's servers, then check again."
    );
  });

  it.skipIf(process.platform === 'win32')(
    'says how it failed, and keeps an answer it printed before failing',
    async () => {
      const dir = await mkdtemp(join(tmpdir(), 'cursor-about-'));
      try {
        const agent = join(dir, 'agent');
        const check = (script: string) =>
          writeFile(agent, `#!/bin/sh\n${script}\n`)
            .then(() => chmod(agent, 0o755))
            .then(() =>
              checkProviderReadiness({ provider: 'cursor', binaryPath: agent, cwd: dir, env: {} })
            );
        expect(await check('echo "Failed to get about info: boom" >&2; exit 1')).toEqual({
          status: 'unknown',
          message:
            "Cursor's agent about failed (exit 1), so its sign-in could not be checked: Failed to get about info: boom",
          models: [],
        });
        expect((await check('echo "User Email: Not logged in"; exit 1')).status).toBe(
          'unauthenticated'
        );
      } finally {
        await rm(dir, { recursive: true, force: true });
      }
    }
  );
});

describe("Grok Build's check, which Cursor became", () => {
  afterEach(() => {
    setGrokBuildEnabled(false);
  });
  // What `grok models` 1.0.106 printed, signed out and with a key in XAI_API_KEY.
  const SIGNED_OUT = 'You are not authenticated.\n\nDefault model: grok-4.6\n';
  const KEYED = 'You are using XAI_API_KEY.\n\nDefault model: grok-4.6\n';

  it('reads how `grok models` says it signs in', () => {
    expect(parseGrokModels(SIGNED_OUT)).toEqual({
      status: 'unauthenticated',
      message: 'Run grok login on this device to sign in.',
      models: [],
    });
    expect(parseGrokModels(KEYED).status).toBe('authenticated');
    expect(parseGrokModels('You are logged in with grok.com.\n')).toEqual({
      status: 'authenticated',
      message: 'Signed in with grok.com.',
      models: [],
    });
    expect(parseGrokModels('You are authenticated via deployment key.').status).toBe(
      'authenticated'
    );
    expect(parseGrokModels('Default model: grok-4.6').status).toBe('unknown');
  });

  it.skipIf(process.platform === 'win32')(
    'asks `grok models`, and Grok Build under Cursor’s name too, with no blank XAI_API_KEY',
    async () => {
      setGrokBuildEnabled(true);
      const dir = await mkdtemp(join(tmpdir(), 'grok-build-'));
      try {
        // Answers `about` as Grok Build does, and `models` by whether a key is set.
        const script = `#!/bin/sh
case "$1" in
  about) echo "grok 1.0.106 (f5c6f2a85b5a)" ;;
  models) if [ -n "\${XAI_API_KEY+set}" ]; then printf '${KEYED}'; else printf '${SIGNED_OUT}'; fi ;;
  *) exit 2 ;;
esac
`;
        for (const name of ['grok', 'agent']) {
          const binaryPath = join(dir, name);
          await writeFile(binaryPath, script);
          await chmod(binaryPath, 0o755);
          const check = (env: Record<string, string>) =>
            checkProviderReadiness({ provider: 'cursor', binaryPath, cwd: dir, env });
          const signedOut = await check({ XAI_API_KEY: ' ' });
          expect(signedOut.status).toBe('unauthenticated');
          expect(signedOut.message).toBe(`Run ${name} login on this device to sign in.`);
          expect(await check({ XAI_API_KEY: 'xai-synthetic' })).toMatchObject({
            status: 'authenticated',
            message: 'Signs in with the xAI API key it was given.',
          });
        }
        // A Cursor key under Grok Build's own name: neither in nor out.
        expect(
          await checkProviderReadiness({
            provider: 'cursor',
            binaryPath: join(dir, 'grok'),
            cwd: dir,
            env: { CURSOR_API_KEY: 'key_synthetic' },
          })
        ).toMatchObject({ status: 'unknown', message: expect.stringContaining('Cursor API key') });
      } finally {
        await rm(dir, { recursive: true, force: true });
      }
    }
  );

  it.skipIf(process.platform === 'win32')(
    'reads Grok Build answering as `agent` from `models` with grok_build off, signed in with `agent login`',
    async () => {
      const dir = await mkdtemp(join(tmpdir(), 'grok-build-'));
      try {
        // Grok Build's installer replaced Cursor's `agent`: its `about` gives only its version.
        const binaryPath = join(dir, 'agent');
        await writeFile(
          binaryPath,
          `#!/bin/sh
case "$1" in
  about) echo "grok 1.0.106 (f5c6f2a85b5a)" ;;
  models) printf '${SIGNED_OUT}' ;;
  *) exit 2 ;;
esac
`
        );
        await chmod(binaryPath, 0o755);
        expect(
          await checkProviderReadiness({ provider: 'cursor', binaryPath, cwd: dir, env: {} })
        ).toEqual({
          status: 'unauthenticated',
          message: 'Run agent login on this device to sign in.',
          models: [],
        });
      } finally {
        await rm(dir, { recursive: true, force: true });
      }
    }
  );
});

describe('verifying a Claude login', () => {
  // A login `claude auth status` reports as signed in, which Google then refuses:
  // a Vertex AI key for a project it can't use.
  it.skipIf(process.platform === 'win32')(
    'takes the test prompt’s refusal over the status check, and only when asked to',
    async () => {
      const dir = await mkdtemp(join(tmpdir(), 'claude-verify-'));
      try {
        const claude = join(dir, 'claude');
        await writeFile(
          claude,
          [
            '#!/bin/sh',
            'if [ "$1" = auth ]; then echo \'{"loggedIn":true}\'; exit 0; fi',
            'echo \'{"type":"result","is_error":true,"result":"Google Cloud authentication failed"}\'',
            'exit 1',
          ].join('\n')
        );
        await chmod(claude, 0o755);
        const check = (verify: boolean) =>
          checkProviderReadiness({
            provider: 'claude',
            binaryPath: claude,
            cwd: dir,
            env: {},
            verify,
          });
        expect((await check(false)).status).toBe('authenticated');
        expect(await check(true)).toMatchObject({
          status: 'unauthenticated',
          message: expect.stringContaining('Google Cloud authentication failed'),
        });
      } finally {
        await rm(dir, { recursive: true, force: true });
      }
    }
  );
});
