import path from 'node:path';

export type FileExists = (candidate: string) => boolean;

/**
 * Windows environment variables are case-insensitive; Node preserves whatever
 * casing the parent process used, so `env.PATH` misses a `Path` inherited from
 * Explorer. Look the key up case-insensitively before reading it.
 */
export function getWindowsEnvKey(env: NodeJS.ProcessEnv, key: string): string | undefined {
  if (env[key] !== undefined) return key;

  const lowerKey = key.toLowerCase();
  return Object.keys(env).find((candidate) => candidate.toLowerCase() === lowerKey);
}

export function getWindowsEnvValue(env: NodeJS.ProcessEnv, key: string): string | undefined {
  const envKey = getWindowsEnvKey(env, key);
  return envKey ? env[envKey] : undefined;
}

export function getWindowsShellExecutable(env: NodeJS.ProcessEnv): string {
  return getWindowsEnvValue(env, 'ComSpec') || 'C:\\Windows\\System32\\cmd.exe';
}

export function getWindowsPathDirs(env: NodeJS.ProcessEnv): string[] {
  const rawPath = getWindowsEnvValue(env, 'PATH') ?? '';
  return rawPath.split(path.win32.delimiter).filter(Boolean);
}

export function getWindowsPathExts(
  env: NodeJS.ProcessEnv,
  options: { powershell?: boolean } = {}
): string[] {
  const rawPathExt =
    getWindowsEnvValue(env, 'PATHEXT') ?? '.COM;.EXE;.BAT;.CMD;.VBS;.VBE;.JS;.JSE;.WSF;.WSH;.MSC';
  const exts = rawPathExt
    .split(';')
    .map((ext) => ext.trim())
    .filter(Boolean)
    .map((ext) => (ext.startsWith('.') ? ext : `.${ext}`));
  if (!options.powershell) return exts;

  const normalized = new Set(exts.map((ext) => ext.toUpperCase()));
  if (!normalized.has('.PS1')) exts.push('.PS1');

  const priority = new Map([
    ['.COM', 0],
    ['.EXE', 1],
    ['.PS1', 2],
    ['.CMD', 3],
    ['.BAT', 4],
  ]);
  return [...exts].sort((a, b) => {
    const aRank = priority.get(a.toUpperCase()) ?? 5;
    const bRank = priority.get(b.toUpperCase()) ?? 5;
    return aRank - bRank;
  });
}

/** What cmd.exe treats specially on a command line. */
const CMD_EXE_META = /([()\][%!^"`<>&|;, *?\t=])/g;

/**
 * cmd.exe ends a command at a line break, and no escaping, carets or quotes,
 * stops it: what follows runs as a command of its own.
 */
const LINE_BREAK = /[\r\n]/;

/**
 * cmd.exe expands `%VAR%` (including dynamic variables like `%=C:%`,
 * non-alphanumeric variable names like `%1%` or `%-var%`, and modifiers like
 * `%VAR:~start,length%` and `%VAR:old=new%`) and batch parameters (`%0`–`%9`,
 * `%*`, `%~…`) before it processes carets or quotes, so caret escaping cannot
 * suppress percent expansion — including when two `%` signs span separate
 * arguments on the assembled command line. A lone `%` not followed by a
 * parameter specifier or a closing `%` (`50%`, `up 10%`, `--format=%s`) is
 * fine.
 */
const PERCENT_EXPANSION = /%(?:[^%]*%|[0-9*~])/;

/** Thrown for a value that cannot be put on a cmd.exe command line safely. */
export class CmdExeLineBreakError extends Error {
  constructor(what: string) {
    super(
      `Refusing to run a Windows batch file with a line break in its ${what}: cmd.exe would run the rest as a separate command.`
    );
    this.name = 'CmdExeLineBreakError';
  }
}

/** Thrown when a value could trigger cmd.exe percent variable or parameter expansion. */
export class CmdExePercentExpansionError extends Error {
  constructor(what: string) {
    super(
      `Refusing to run a Windows batch file with percent expansion in its ${what}: cmd.exe expands environment variables before escaping.`
    );
    this.name = 'CmdExePercentExpansionError';
  }
}

/** Thrown when a program path contains a double quote, which Windows paths cannot contain and cmd.exe would use to break out of the quoted command token. */
export class CmdExeQuoteError extends Error {
  constructor(what: string) {
    super(
      `Refusing to run a Windows batch file with a double quote in its ${what}: cmd.exe would break out of the quoted command token.`
    );
    this.name = 'CmdExeQuoteError';
  }
}

/**
 * A program path for a cmd.exe command line: forward slashes normalized to
 * backslashes so cmd.exe does not read them as option switches, and wrapped in
 * double quotes so spaces and other cmd.exe metacharacters stay inside the
 * executable token.
 */
export function escapeCmdExeCommand(command: string): string {
  if (LINE_BREAK.test(command)) throw new CmdExeLineBreakError('program path');
  if (PERCENT_EXPANSION.test(command)) throw new CmdExePercentExpansionError('program path');
  if (command.includes('"')) throw new CmdExeQuoteError('program path');
  return `"${command.replaceAll('/', '\\')}"`;
}

/**
 * One argument for a cmd.exe command line that runs a batch file: quoted for
 * the C runtime parser of the program the batch file starts (backslashes
 * before a quote or the closing quote doubled, and embedded quotes doubled as
 * `""` so cmd.exe's quote state stays balanced), then caret-escaped for
 * cmd.exe — twice, since the batch file's `%*` or `"%1"` is parsed by cmd.exe
 * a second time.
 */
export function escapeCmdExeArgument(argument: string): string {
  if (LINE_BREAK.test(argument)) throw new CmdExeLineBreakError('arguments');
  if (PERCENT_EXPANSION.test(argument)) throw new CmdExePercentExpansionError('arguments');
  const quoted = `"${argument.replace(/(\\*)"/g, '$1$1""').replace(/(\\*)$/, '$1$1')}"`;
  return quoted.replace(CMD_EXE_META, '^$1').replace(CMD_EXE_META, '^$1');
}

function hasWindowsPathSeparator(command: string): boolean {
  return command.includes('\\') || command.includes('/');
}

/**
 * Resolves a command to a concrete file on Windows, walking PATHEXT when the
 * command does not already carry an extension. Returns null when no candidate
 * exists.
 *
 * Bare command names are only searched on `PATH` — `cmd.exe` searches the
 * current directory first, but an exec call resolving a bare name must not pick
 * up a binary sitting in the user's repository. `cwd` is only used to resolve
 * relative command paths that contain a path separator.
 */
export function resolveWindowsCommandPath({
  command,
  cwd,
  env,
  fileExists,
  powershell = false,
}: {
  command: string;
  cwd?: string;
  env: NodeJS.ProcessEnv;
  fileExists: FileExists;
  powershell?: boolean;
}): string | null {
  let baseCandidates: string[];
  if (path.win32.isAbsolute(command)) {
    baseCandidates = [command];
  } else if (hasWindowsPathSeparator(command)) {
    baseCandidates = cwd === undefined ? [] : [path.win32.join(cwd, command)];
  } else {
    baseCandidates = getWindowsPathDirs(env).map((dir) => path.win32.join(dir, command));
  }

  const exts = path.win32.extname(command) ? [''] : getWindowsPathExts(env, { powershell });

  for (const base of baseCandidates) {
    for (const ext of exts) {
      const candidate = `${base}${ext}`;
      if (fileExists(candidate)) return candidate;
    }
  }

  return null;
}

export type ExecFileSpawn = {
  command: string;
  args: string[];
  /**
   * True when `args` is a pre-quoted cmd.exe command line that Node must pass
   * through untouched. Feed straight into the `windowsVerbatimArguments`
   * option of child_process.
   */
  windowsVerbatimArguments: boolean;
};

/**
 * Rewrites an argv pair so `child_process.execFile`/`spawn` can run it without
 * a shell on Windows.
 *
 * npm-global CLIs install as `.cmd`/`.bat` shims, and since Node's
 * CVE-2024-27980 hardening a shell-less spawn of one fails with EINVAL. The
 * shim has to go through cmd.exe — but via an explicit `ComSpec /d /s /c` with
 * a hand-quoted command line, not `shell: true`, which is the argument
 * injection hole that hardening closed.
 *
 * Everything else (including plain `.exe`s and every non-Windows platform) is
 * returned unchanged.
 */
export function resolveExecFileSpawn({
  command,
  args,
  platform,
  env,
  cwd,
  fileExists,
}: {
  command: string;
  args: string[];
  platform: NodeJS.Platform;
  env: NodeJS.ProcessEnv;
  cwd?: string;
  fileExists: FileExists;
}): ExecFileSpawn {
  if (platform !== 'win32') {
    return { command, args, windowsVerbatimArguments: false };
  }

  // A bare name that isn't on PATH is left to fail in child_process rather
  // than handed to cmd.exe, which would search the current directory first. A
  // path the caller spelled out is theirs to run.
  const resolved =
    resolveWindowsCommandPath({ command, cwd, env, fileExists }) ??
    (hasWindowsPathSeparator(command) ? command : null);
  if (!resolved) {
    return { command, args, windowsVerbatimArguments: false };
  }
  const ext = path.win32.extname(resolved).toLowerCase();

  if ((ext !== '.cmd' && ext !== '.bat') || !hasWindowsPathSeparator(resolved)) {
    return { command: resolved, args, windowsVerbatimArguments: false };
  }

  const commandLine = [escapeCmdExeCommand(resolved), ...args.map(escapeCmdExeArgument)].join(' ');
  // cmd.exe reads one line, so a `%` in the command or one argument and a `%`
  // in a later one still delimit a variable reference.
  if (PERCENT_EXPANSION.test(commandLine)) {
    throw new CmdExePercentExpansionError('arguments');
  }
  return {
    command: getWindowsShellExecutable(env),
    args: ['/d', '/s', '/c', `"${commandLine}"`],
    windowsVerbatimArguments: true,
  };
}
