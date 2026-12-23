import { execFileSync } from 'node:child_process';
import { describe, expect, it } from 'vitest';
import type { CommandContext } from '../capabilities/prompt';
import { buildStandardCommand, quoteShellArg, wrapWithStdinPipe } from './standard-command';

describe('quoteShellArg', () => {
  it('returns empty single quotes for empty input', () => {
    expect(quoteShellArg('')).toBe("''");
  });

  it('leaves safe simple tokens unquoted', () => {
    expect(quoteShellArg('claude')).toBe('claude');
    expect(quoteShellArg('--model=sonnet-4')).toBe('--model=sonnet-4');
  });

  it('quotes shell reserved words and variable assignments', () => {
    expect(quoteShellArg('eval')).toBe("'eval'");
    expect(quoteShellArg('FOO=bar')).toBe("'FOO=bar'");
  });

  it('strips NUL bytes', () => {
    expect(quoteShellArg('ab\0cd')).toBe('abcd');
    expect(quoteShellArg('\0')).toBe("''");
  });

  it('escapes embedded single quotes using the 4-char POSIX sequence', () => {
    const payload = "'; id; echo '";
    const quoted = quoteShellArg(payload);
    expect(quoted).toBe("''\\''; id; echo '\\'''");
  });
});

describe('wrapWithStdinPipe', () => {
  it('neutralizes command injection payloads in prompt and args when executed by bash', () => {
    const maliciousPrompt = "'; id; echo '$(uname)' `id` $HOME '";
    const cmd = wrapWithStdinPipe(
      {
        command: 'cat',
        args: [],
        env: { TEST_VAR: '1' },
      },
      maliciousPrompt
    );

    expect(cmd.command).toBe('bash');
    expect(cmd.args[0]).toBe('-c');
    expect(cmd.env).toEqual({ TEST_VAR: '1' });

    const output = execFileSync(cmd.command, cmd.args, { encoding: 'utf8' });
    expect(output).toBe(`${maliciousPrompt}\n`);
  });

  it('preserves legitimate prompts via buildStandardCommand with initialPromptViaStdinPipe', () => {
    const ctx: CommandContext = {
      cli: 'cat',
      autoApprove: false,
      autoMode: false,
      isResuming: false,
      sessionId: 'sess-1',
      model: '',
      initialPrompt: 'Hello world',
    };

    const cmd = buildStandardCommand(ctx, {
      initialPromptViaStdinPipe: true,
    });

    expect(cmd.command).toBe('bash');
    const output = execFileSync(cmd.command, cmd.args, { encoding: 'utf8' });
    expect(output).toBe('Hello world\n');
  });
});
