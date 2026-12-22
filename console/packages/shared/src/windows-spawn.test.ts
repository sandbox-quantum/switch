import { describe, expect, it } from 'vitest';
import {
  CmdExeLineBreakError,
  CmdExePercentExpansionError,
  CmdExeQuoteError,
  getWindowsEnvValue,
  escapeCmdExeArgument,
  escapeCmdExeCommand,
  resolveExecFileSpawn,
  resolveWindowsCommandPath,
} from './windows-spawn';

const WINDOWS_ENV: NodeJS.ProcessEnv = {
  Path: 'C:\\Program Files\\nodejs;C:\\Windows\\System32',
  PATHEXT: '.COM;.EXE;.BAT;.CMD',
  ComSpec: 'C:\\Windows\\System32\\cmd.exe',
};

function existsIn(paths: string[]) {
  const set = new Set(paths.map((p) => p.toLowerCase()));
  return (candidate: string) => set.has(candidate.toLowerCase());
}

describe('getWindowsEnvValue', () => {
  it('finds a key whose casing differs from the request', () => {
    expect(getWindowsEnvValue(WINDOWS_ENV, 'PATH')).toBe(WINDOWS_ENV.Path);
  });

  it('returns undefined when nothing matches', () => {
    expect(getWindowsEnvValue(WINDOWS_ENV, 'NOPE')).toBeUndefined();
  });
});

describe('escapeCmdExeCommand', () => {
  it('quotes a program path so spaces and other metacharacters stay in the command token', () => {
    expect(escapeCmdExeCommand('C:\\Program Files (x86)\\npm.cmd')).toBe(
      '"C:\\Program Files (x86)\\npm.cmd"'
    );
    expect(escapeCmdExeCommand('C:\\dir\twith=delim\\npm.cmd')).toBe(
      '"C:\\dir\twith=delim\\npm.cmd"'
    );
  });

  it('normalizes forward slashes to backslashes so cmd.exe does not parse them as switches', () => {
    expect(escapeCmdExeCommand('C:/Program Files/nodejs/npm.cmd')).toBe(
      '"C:\\Program Files\\nodejs\\npm.cmd"'
    );
    expect(escapeCmdExeCommand('cmd/c/calc.exe;.bat')).toBe('"cmd\\c\\calc.exe;.bat"');
  });

  it('refuses a program path with a line break, which no escaping neutralises', () => {
    for (const command of ['C:\\app\nname.cmd', 'C:\\app\rname.cmd'])
      expect(() => escapeCmdExeCommand(command)).toThrow(CmdExeLineBreakError);
  });

  it('refuses a program path with a double quote, which would invert cmd.exe quote state', () => {
    for (const command of ['test\\foo".cmd', 'C:\\"Program Files"\\npm.cmd'])
      expect(() => escapeCmdExeCommand(command)).toThrow(CmdExeQuoteError);
  });

  it('refuses a program path with percent expansion', () => {
    for (const command of [
      'C:\\%USERNAME%\\npm.cmd',
      'C:\\%LOCALAPPDATA:~0,2%\\npm.cmd',
      '%=C:%\\npm.cmd',
      'C:\\%1%\\npm.cmd',
      'C:\\%0%\\npm.cmd',
      'C:\\%1\\npm.cmd',
      '%~dp0npm.cmd',
    ])
      expect(() => escapeCmdExeCommand(command)).toThrow(CmdExePercentExpansionError);
  });
});

describe('escapeCmdExeArgument', () => {
  it('quotes, then caret-escapes twice for the batch file’s own pass', () => {
    expect(escapeCmdExeArgument('a&b')).toBe('^^^"a^^^&b^^^"');
    expect(escapeCmdExeArgument('100%')).toBe('^^^"100^^^%^^^"');
    expect(escapeCmdExeArgument('a\tb=c')).toBe('^^^"a^^^\tb^^^=c^^^"');
    expect(escapeCmdExeArgument('& calc.exe & rem ')).toBe(
      '^^^"^^^&^^^ calc.exe^^^ ^^^&^^^ rem^^^ ^^^"'
    );
  });

  it('refuses an argument with a line break, which cmd.exe reads as a new command', () => {
    for (const argument of ['test\ncalc.exe', 'test\r\ncalc.exe', 'test\rcalc.exe'])
      expect(() => escapeCmdExeArgument(argument)).toThrow(CmdExeLineBreakError);
  });

  it('refuses an argument with percent variable or parameter expansion', () => {
    for (const argument of [
      '%FOO%',
      '"%FOO%"',
      '%PATH%',
      '%CMDCMDLINE%',
      '%PATH:~0,5%',
      '%PATH:a=b%',
      'x%_x%y',
      '%=C:%',
      '%=C:%\\..\\..\\windows\\system32\\calc.exe',
      '%=ExitCode%',
      '%1%',
      '%0%',
      '%20%',
      '%-VAR%',
      '%.VAR%',
      '% up 10%',
      '50% & calc.exe & 50%',
      '%~dp0%',
      'https://host/a%20b%20c',
      '%-var%',
      '%.env%',
      '%(cmd)%',
      '%0',
      '%1',
      '%*',
      '%~1',
      '%~dp0',
      '%~f0',
      '%~dp0calc.exe',
    ])
      expect(() => escapeCmdExeArgument(argument)).toThrow(CmdExePercentExpansionError);
  });

  it('accepts a lone percent sign, which cmd.exe does not expand on a command line', () => {
    for (const argument of ['50%', 'up 10%', '--format=%s'])
      expect(() => escapeCmdExeArgument(argument)).not.toThrow();
  });

  it('escapes an embedded quote and the backslashes before it for the C runtime and cmd.exe', () => {
    expect(escapeCmdExeArgument('say "hi"')).toBe('^^^"say^^^ ^^^"^^^"hi^^^"^^^"^^^"');
    expect(escapeCmdExeArgument('say \\"hi\\"')).toBe('^^^"say^^^ \\\\^^^"^^^"hi\\\\^^^"^^^"^^^"');
    expect(escapeCmdExeArgument('test"&calc.exe')).toBe('^^^"test^^^"^^^"^^^&calc.exe^^^"');
    expect(escapeCmdExeArgument('C:\\dir\\')).toBe('^^^"C:\\dir\\\\^^^"');
  });
});

describe('resolveWindowsCommandPath', () => {
  it('walks PATHEXT over the PATH directories', () => {
    const resolved = resolveWindowsCommandPath({
      command: 'npm',
      env: WINDOWS_ENV,
      fileExists: existsIn(['C:\\Program Files\\nodejs\\npm.cmd']),
    });
    // The resolved name carries the PATHEXT casing, which cmd.exe accepts.
    expect(resolved).toBe('C:\\Program Files\\nodejs\\npm.CMD');
  });

  it('does not search the working directory for bare command names', () => {
    const repoOnly = existsIn(['C:\\repo\\npm.cmd']);
    expect(
      resolveWindowsCommandPath({ command: 'npm', env: WINDOWS_ENV, fileExists: repoOnly })
    ).toBeNull();
    expect(
      resolveWindowsCommandPath({
        command: 'npm',
        cwd: 'C:\\repo',
        env: WINDOWS_ENV,
        fileExists: repoOnly,
      })
    ).toBeNull();

    const repoAndPath = existsIn(['C:\\repo\\npm.cmd', 'C:\\Program Files\\nodejs\\npm.cmd']);
    expect(
      resolveWindowsCommandPath({
        command: 'npm',
        cwd: 'C:\\repo',
        env: WINDOWS_ENV,
        fileExists: repoAndPath,
      })
    ).toBe('C:\\Program Files\\nodejs\\npm.CMD');
  });

  it('resolves relative command paths with a separator against cwd when given', () => {
    const fileExists = existsIn(['C:\\repo\\npm.cmd', 'C:\\repo\\scripts\\build.cmd']);
    expect(
      resolveWindowsCommandPath({ command: '.\\npm', env: WINDOWS_ENV, fileExists })
    ).toBeNull();
    expect(
      resolveWindowsCommandPath({
        command: '.\\npm',
        cwd: 'C:\\repo',
        env: WINDOWS_ENV,
        fileExists,
      })
    ).toBe('C:\\repo\\npm.CMD');
    expect(
      resolveWindowsCommandPath({
        command: 'scripts\\build',
        cwd: 'C:\\repo',
        env: WINDOWS_ENV,
        fileExists,
      })
    ).toBe('C:\\repo\\scripts\\build.CMD');
  });

  it('resolves a bare command that already has an extension on PATH without searching cwd', () => {
    const fileExists = existsIn(['C:\\repo\\npm.cmd', 'C:\\Program Files\\nodejs\\npm.cmd']);
    expect(
      resolveWindowsCommandPath({
        command: 'npm.cmd',
        cwd: 'C:\\repo',
        env: WINDOWS_ENV,
        fileExists,
      })
    ).toBe('C:\\Program Files\\nodejs\\npm.cmd');
    expect(
      resolveWindowsCommandPath({
        command: 'npm.cmd',
        cwd: 'C:\\repo',
        env: WINDOWS_ENV,
        fileExists: existsIn(['C:\\repo\\npm.cmd']),
      })
    ).toBeNull();
  });
});

describe('resolveExecFileSpawn', () => {
  it('passes argv through untouched off Windows', () => {
    const spawn = resolveExecFileSpawn({
      command: 'npm',
      args: ['root', '-g'],
      platform: 'darwin',
      env: {},
      fileExists: () => true,
    });
    expect(spawn).toEqual({
      command: 'npm',
      args: ['root', '-g'],
      windowsVerbatimArguments: false,
    });
  });

  it('routes a .cmd shim through cmd.exe with a quoted command line', () => {
    const spawn = resolveExecFileSpawn({
      command: 'npm',
      args: ['root', '-g'],
      platform: 'win32',
      env: WINDOWS_ENV,
      fileExists: existsIn(['C:\\Program Files\\nodejs\\npm.cmd']),
    });

    expect(spawn.command).toBe('C:\\Windows\\System32\\cmd.exe');
    expect(spawn.args).toEqual([
      '/d',
      '/s',
      '/c',
      '""C:\\Program Files\\nodejs\\npm.CMD" ^^^"root^^^" ^^^"-g^^^""',
    ]);
    expect(spawn.windowsVerbatimArguments).toBe(true);
  });

  it('resolves a bare .cmd command on PATH so cmd.exe cannot pick up one in cwd', () => {
    const spawn = resolveExecFileSpawn({
      command: 'npm.cmd',
      args: ['--version'],
      platform: 'win32',
      cwd: 'C:\\repo',
      env: WINDOWS_ENV,
      fileExists: existsIn(['C:\\repo\\npm.cmd', 'C:\\Program Files\\nodejs\\npm.cmd']),
    });

    expect(spawn.command).toBe('C:\\Windows\\System32\\cmd.exe');
    expect(spawn.args).toEqual([
      '/d',
      '/s',
      '/c',
      '""C:\\Program Files\\nodejs\\npm.cmd" ^^^"--version^^^""',
    ]);
    expect(spawn.windowsVerbatimArguments).toBe(true);
  });

  it('does not route an unresolved bare .cmd command through cmd.exe', () => {
    const spawn = resolveExecFileSpawn({
      command: 'npm.cmd',
      args: ['--version'],
      platform: 'win32',
      cwd: 'C:\\repo',
      env: WINDOWS_ENV,
      fileExists: existsIn(['C:\\repo\\npm.cmd']),
    });

    expect(spawn).toEqual({
      command: 'npm.cmd',
      args: ['--version'],
      windowsVerbatimArguments: false,
    });
  });

  it('runs a relative .cmd path through cmd.exe when no cwd is given', () => {
    const spawn = resolveExecFileSpawn({
      command: 'scripts\\build.cmd',
      args: [],
      platform: 'win32',
      env: WINDOWS_ENV,
      fileExists: existsIn([]),
    });

    expect(spawn.command).toBe('C:\\Windows\\System32\\cmd.exe');
    expect(spawn.args).toEqual(['/d', '/s', '/c', '""scripts\\build.cmd""']);
    expect(spawn.windowsVerbatimArguments).toBe(true);
  });
  it('spawns a resolved .exe directly', () => {
    const spawn = resolveExecFileSpawn({
      command: 'where',
      args: ['git'],
      platform: 'win32',
      env: WINDOWS_ENV,
      fileExists: existsIn(['C:\\Windows\\System32\\where.exe']),
    });

    expect(spawn).toEqual({
      command: 'C:\\Windows\\System32\\where.EXE',
      args: ['git'],
      windowsVerbatimArguments: false,
    });
  });

  it('honours an explicit .cmd path that was never on PATH', () => {
    const spawn = resolveExecFileSpawn({
      command: 'D:\\tools\\claude.cmd',
      args: ['--version'],
      platform: 'win32',
      env: WINDOWS_ENV,
      fileExists: () => false,
    });

    expect(spawn.command).toBe('C:\\Windows\\System32\\cmd.exe');
    expect(spawn.args[3]).toBe('""D:\\tools\\claude.cmd" ^^^"--version^^^""');
  });

  it('normalizes forward slashes in a batch path so cmd.exe cannot read them as switches', () => {
    const spawn = resolveExecFileSpawn({
      command: 'cmd/c/calc.exe;.bat',
      args: [],
      platform: 'win32',
      env: WINDOWS_ENV,
      fileExists: () => false,
    });

    expect(spawn.command).toBe('C:\\Windows\\System32\\cmd.exe');
    expect(spawn.args).toEqual(['/d', '/s', '/c', '""cmd\\c\\calc.exe;.bat""']);
    expect(spawn.windowsVerbatimArguments).toBe(true);
  });

  it('refuses a batch path containing a double quote so it cannot invert argument quoting', () => {
    expect(() =>
      resolveExecFileSpawn({
        command: 'test\\foo".cmd',
        args: ['& calc.exe &'],
        platform: 'win32',
        env: WINDOWS_ENV,
        fileExists: () => true,
      })
    ).toThrow(CmdExeQuoteError);
  });

  it('refuses to build a batch command line from an argument with a line break', () => {
    expect(() =>
      resolveExecFileSpawn({
        command: 'npm',
        args: ['test\ncalc.exe'],
        platform: 'win32',
        env: WINDOWS_ENV,
        fileExists: existsIn(['C:\\Program Files\\nodejs\\npm.cmd']),
      })
    ).toThrow(CmdExeLineBreakError);
  });

  it('refuses to build a batch command line that could trigger percent expansion', () => {
    for (const args of [
      ['%PATH%'],
      ['%FOO:~0,5%'],
      ['%=C:%'],
      ['%1%'],
      ['%=ExitCode%'],
      ['%0'],
      ['%1'],
      ['%*'],
      ['%~1'],
      ['%~dp0'],
      ['%COMSPEC', '%'],
      ['%APPDATA', '%'],
      ['%', 'PATH%'],
      ['foo%', 'bar%'],
      ['--flag=%', 'COMSPEC%'],
      ['%PATH:~0,1', '%'],
      ['%COMSPEC', '~0,1%'],
      ['100%', '200%'],
    ]) {
      expect(() =>
        resolveExecFileSpawn({
          command: 'npm',
          args,
          platform: 'win32',
          env: WINDOWS_ENV,
          fileExists: existsIn(['C:\\Program Files\\nodejs\\npm.cmd']),
        })
      ).toThrow(CmdExePercentExpansionError);
    }

    expect(() =>
      resolveExecFileSpawn({
        command: 'C:\\dir%name\\npm.cmd',
        args: ['PATH%'],
        platform: 'win32',
        env: WINDOWS_ENV,
        fileExists: () => false,
      })
    ).toThrow(CmdExePercentExpansionError);
  });

  it('runs a batch file with a lone percent sign in an argument', () => {
    for (const args of [['50%', '--format=json'], ['up 10%', '--other'], ['--format=%s']]) {
      expect(() =>
        resolveExecFileSpawn({
          command: 'npm',
          args,
          platform: 'win32',
          env: WINDOWS_ENV,
          fileExists: existsIn(['C:\\Program Files\\nodejs\\npm.cmd']),
        })
      ).not.toThrow();
    }
  });

  it('passes a line break through untouched where no cmd.exe is involved', () => {
    expect(
      resolveExecFileSpawn({
        command: 'node',
        args: ['-e', 'a\nb'],
        platform: 'linux',
        env: {},
        fileExists: () => false,
      }).args
    ).toEqual(['-e', 'a\nb']);
  });
});
