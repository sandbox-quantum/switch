import { describe, expect, it } from 'vitest';
import { isValidEnvVarName, quoteCshArg, quoteNestedShellArg, quoteShellArg } from './shellEscape';

describe('shellEscape', () => {
  describe('quoteShellArg', () => {
    it('wraps values in single quotes and escapes embedded single quotes for POSIX shells', () => {
      expect(quoteShellArg("foo'; id; 'bar")).toBe("'foo'\\''; id; '\\''bar'");
    });
  });

  describe('quoteNestedShellArg', () => {
    it('escapes embedded single quotes using double-quoted single quotes for nested POSIX commands', () => {
      expect(quoteNestedShellArg("foo'; id; 'bar")).toBe('\'foo\'"\'"\'; id; \'"\'"\'bar\'');
    });
  });

  describe('quoteCshArg', () => {
    it('escapes embedded single quotes using double-quoted single quotes for csh/tcsh', () => {
      expect(quoteCshArg("foo'; id; 'bar")).toBe("'foo'\"'\"'; id; '\"'\"'bar'");
    });

    it('escapes history expansion and embedded newlines for csh/tcsh', () => {
      expect(quoteCshArg("bar!\nbaz'qux")).toBe("'bar\\!\\\nbaz'\"'\"'qux'");
    });
  });

  describe('isValidEnvVarName', () => {
    it('accepts valid POSIX env var names and rejects invalid ones', () => {
      expect(isValidEnvVarName('FOO_BAR_1')).toBe(true);
      expect(isValidEnvVarName('_PRIVATE')).toBe(true);
      expect(isValidEnvVarName('1INVALID')).toBe(false);
      expect(isValidEnvVarName('BAD-NAME')).toBe(false);
    });
  });
});
