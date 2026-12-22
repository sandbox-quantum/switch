import { execFileSync } from 'node:child_process';
import { describe, expect, it } from 'vitest';
import type { CommandContext } from '../capabilities/prompt';
import { buildStandardCommand, quoteShellArg, wrapWithStdinPipe } from './standard-command';

describe('quoteShellArg', () => {
  it('returns empty single-quoted string for empty input', () => {
    expect(quoteShellArg('')).toBe("''");
  });

  it('leaves safe alphanumeric and flag arguments unquoted', () => {
    expect(quoteShellArg('claude')).toBe('claude');
    expect(quoteShellArg('/usr/local/bin/claude')).toBe('/usr/local/bin/claude');
    expect(quoteShellArg('--permission-mode=auto')).toBe('--permission-mode=auto');
  });

  it('escapes embedded single quotes with the 4-character POSIX sequence', () => {
    expect(quoteShellArg("'; id; #")).toBe("''\\''; id; #'");
    expect(quoteShellArg("foo'; id; 'bar")).toBe("'foo'\\''; id; '\\''bar'");
  });

  it('quotes variable assignment tokens and shell reserved words', () => {
    expect(quoteShellArg('FOO=bar')).toBe("'FOO=bar'");
    expect(quoteShellArg('LD_PRELOAD=/tmp/evil.so')).toBe("'LD_PRELOAD=/tmp/evil.so'");
    expect(quoteShellArg('eval')).toBe("'eval'");
    expect(quoteShellArg('time')).toBe("'time'");
  });

  it('strips null bytes', () => {
    expect(quoteShellArg('hello\0world')).toBe('helloworld');
    expect(quoteShellArg("';\0 id; #")).toBe("''\\''; id; #'");
  });
});

describe('wrapWithStdinPipe and buildStandardCommand', () => {
  const baseCtx: CommandContext = {
    cli: 'cat',
    autoApprove: false,
    autoMode: false,
    isResuming: false,
    sessionId: 'session-123',
    model: '',
  };

  it('safely pipes legitimate initial prompts via stdin without shell expansion', () => {
    const prompt = 'Fix the bug in src/index.ts';
    const cmd = buildStandardCommand(
      { ...baseCtx, initialPrompt: prompt },
      { initialPromptViaStdinPipe: true }
    );

    expect(cmd.command).toBe('bash');
    expect(cmd.args[0]).toBe('-c');
    const output = execFileSync(cmd.command, cmd.args, { encoding: 'utf8' });
    expect(output).toBe(`${prompt}\n`);
  });

  it('prevents command injection when prompt or args contain single quotes and shell metacharacters', () => {
    const maliciousPrompt = "'; id; echo INJECTED; $(id) `id` '";
    const cmd = buildStandardCommand(
      {
        ...baseCtx,
        initialPrompt: maliciousPrompt,
      },
      { initialPromptViaStdinPipe: true }
    );

    const output = execFileSync(cmd.command, cmd.args, { encoding: 'utf8' });
    expect(output).toBe(`${maliciousPrompt}\n`);
    expect(output).not.toContain('uid=');
    expect(output).not.toContain('INJECTED\n');
  });

  it('prevents command injection in wrapWithStdinPipe command and args', () => {
    const wrapped = wrapWithStdinPipe(
      {
        command: 'printf',
        args: ['%s\\n', "arg1'; id; #", '$(id)'],
        env: { TEST_VAR: '1' },
      },
      "'; id; #"
    );

    expect(wrapped.env).toEqual({ TEST_VAR: '1' });
    const output = execFileSync(wrapped.command, wrapped.args, { encoding: 'utf8' });
    expect(output).toBe("arg1'; id; #\n$(id)\n");
  });
});
